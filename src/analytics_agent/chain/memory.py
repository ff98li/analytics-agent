"""Worked examples for the chain planner (release chain9, memory on).

The planner's adapter may show one verified worked example (a demonstration:
a hand-written chain for another request) in the user message of every step
of a trajectory.  This module holds everything of that feature outside the
adapter:

- the leak rules L1 to L6 a demonstration must pass against the development
  cases (``leak_findings``), and the structure labels (``structure_label``);
- the pool build: demonstrations data to a store file of the existing
  ``analytics_agent.learning`` backend, with every check (``build_store``);
- start-up retrieval (``open_and_choose``): the store is opened, read once per
  trajectory and closed before the adapter serves; every failure ends in "no
  example" with the reason recorded, never in an exception;
- the ranking process (``RankerSpec``, ``run_ranker``): one call per privacy
  scope of a standalone script that ranks the eligible episodes for the
  requests on standard input and answers their scores (protocol
  ``chain9-rank/v1``); ``open_and_choose`` and ``build_store`` use it instead
  of the store's ranking when one is given, and a failed call is "no example",
  never a fallback to the store;
- the block (``render_block``, ``block_for_step``): one JSON line under the key
  ``worked_example`` of the step's user message, at most
  ``MEMORY_BLOCK_MAX_BYTES`` added bytes, never shortened;
- the archive (``write_run_episodes``): one ``dev``, non-retrievable episode per
  trajectory of a run, from the adapter's records, into a store of its own that
  holds no pool episode.

``analytics_agent.learning`` (and with it ``sqlite3``) is imported only inside
the functions that need it, so importing this module opens and loads nothing
of the store.  The adapter imports this module only with ``--memory on``.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import subprocess
import sys
import time
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from analytics_agent.catalog.canonical import loads_strict
from analytics_agent.chain.sqlcompile import ROW_CAP
from analytics_agent.chain.step import STEP_BUDGET, Materialized, step_context, validate_step
from analytics_agent.dynamic.models import ContextPackage, GenerationInput

MEMORY_MODES = ("off", "on")
MEMORY_VERSION = "chain9-memory/v1"
BLOCK_KEY = "worked_example"
# The joiner ",\n" before the key and "worked_example: " in front of the block.
BLOCK_OVERHEAD_BYTES = len(",\n".encode("utf-8")) + len(f"{BLOCK_KEY}: ".encode("utf-8"))
MEMORY_BLOCK_MAX_BYTES = 3000
MEMORY_TENANT = "cp5105-chain"
MEMORY_RETRIEVE_LIMIT = 100
RANKING_KEPT = 4
# The ranking process of release chain9: one file, one call per scope.
RANK_PROTOCOL_VERSION = "chain9-rank/v1"
RANKER_TIMEOUT_SECONDS = 60
RANKER_OUTPUT_MAX_BYTES = 1048576
RANKER_BACKEND_MAX_BYTES = 4000
RANKER_DETAIL_KEYS = 8
RANKER_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
DEMO_KIND = "chain-demonstration"
DEMO_ATTRIBUTES_VERSION = "chain9-demonstration/v1"
DEMO_COLLECTION_SCHEMA = "chain-demonstration-collection/v1"
DEMO_ID_RE = re.compile(r"^demo-v01-[a-z0-9-]{1,48}$")
RUN_EPISODE_KIND = "chain-run-episode"
RUN_EPISODE_ATTRIBUTES_VERSION = "chain9-episode/v1"
RUN_LABEL_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
POOL_RECORD_VERSION = "chain9-pool/v1"
ARCHIVE_RECORD_VERSION = "chain9-archive/v1"
START_RECORD_VERSION = "chain9-memory-start/v1"
# Release chain10, Part B: the expected choices a strict job checks against.
EXPECTED_VERSION = "chain10-expected/v1"
BLOCK_PURPOSE = (
    "A verified chain for a different request, shown only to illustrate the step plan "
    "format and how the steps of a chain connect. Its symbols, dates, literals, table "
    "names and outputs belong to that request, not to this one: plan this request from "
    "its own allowed inputs, required outputs, schema package and chain state."
)
EXEMPT_INTEGERS = range(0, 101)
EXEMPT_LABELS = ("Q1", "Q2", "Q3", "Q4")
# The leak rule L5: no run of this many tokens of a development request.
LEAK_TOKEN_RUN = 12
DEV_CASE_PREFIX = "dev-v02-"
SQLITE_HEADER = b"SQLite format 3\x00"
# The adapter's received_at format (adapter.STAMP_FORMAT; not imported, see above).
STAMP_FORMAT = "%Y-%m-%dT%H:%M:%S%z"
# Paths under these directory names are never an input (leak rule L4).
FORBIDDEN_PATH_PARTS = ("release-reference", "evaluation-only")
_SELF_QUERY_SENTINEL = "\x00chain9-self-retrieval\x00"
_CALL_RE = re.compile(r"^call-(\d{3})\.json$")
_IDENTIFIER_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]*")
_DATE_PREFIX_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:[T ].*)?$")


# -- small helpers ---------------------------------------------------------------

def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_text(text: str) -> str:
    return _sha256_bytes(text.encode("utf-8"))


def _sha256_file(path: Path) -> str:
    return _sha256_bytes(Path(path).read_bytes())


def _compact(value: Any) -> str:
    """Compact JSON in the value's own key order (a plan as it was authored)."""

    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def plan_sha256(plan: Any) -> str:
    """sha256 of the compact JSON of a plan with sorted keys."""

    return _sha256_text(json.dumps(plan, ensure_ascii=False, separators=(",", ":"),
                                   sort_keys=True, allow_nan=False))


def _write_json(path: Path, value: Any) -> None:
    """sort_keys, indent 2, mode 0600, through a temporary file and os.replace."""

    path = Path(path)
    temporary = path.with_name(path.name + ".tmp")
    with open(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600),
              "w", encoding="utf-8") as handle:
        json.dump(value, handle, indent=2, sort_keys=True, ensure_ascii=False)
        handle.write("\n")
    os.replace(temporary, path)


def _write_lines(path: Path, lines: Sequence[str]) -> None:
    path = Path(path)
    temporary = path.with_name(path.name + ".tmp")
    with open(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600),
              "w", encoding="utf-8") as handle:
        for line in lines:
            handle.write(line + "\n")
    os.replace(temporary, path)


def _binding_values(binding: Any) -> list[Any]:
    """The literal values of one allowed-input binding (as a dict or a model)."""

    if not isinstance(binding, Mapping):
        binding = binding.model_dump(mode="python", warnings=False)
    kind = binding.get("kind")
    if kind == "literal_list":
        return list(binding.get("values") or [])
    if kind == "scalar":
        return [binding.get("value")]
    if kind == "range":
        return [binding.get("lo"), binding.get("hi")]
    return []


def forbidden_path(path: Path | str) -> bool:
    """Leak rule L4 for inputs: a path under release-reference/ or evaluation-only/."""

    return any(part in FORBIDDEN_PATH_PARTS for part in Path(path).parts)


def is_line_breaking(character: str) -> bool:
    """A control character (category Cc) or U+2028/U+2029: every character on
    which str.splitlines() splits is one of these."""

    return unicodedata.category(character) in ("Cc", "Zl", "Zp")


# -- scope values -------------------------------------------------------------------

def privacy_scope(case: GenerationInput) -> str:
    return f"{case.policy.policy_version}:{case.policy.execution_domain}"


def catalog_version(context: ContextPackage) -> str:
    return context.context_id


def context_sha256(pack_dir: Path) -> str:
    return _sha256_file(Path(pack_dir) / "context.json")


@dataclass(frozen=True)
class PackData:
    """The development pack as this module needs it (no import of the adapter)."""

    context: ContextPackage
    dev_cases: tuple[GenerationInput, ...]  # cases.json only: the development cases
    cases: dict[str, GenerationInput]  # every case of the pack, the scripted one included
    context_sha256: str
    binding_sha256: str


def load_pack(pack_dir: Path) -> PackData:
    pack_dir = Path(pack_dir)

    def read(name: str) -> Any:
        return loads_strict((pack_dir / name).read_text(encoding="utf-8"))

    context = ContextPackage.model_validate(read("context.json"))
    dev_cases = tuple(GenerationInput.model_validate(raw) for raw in read("cases.json")["cases"])
    cases = {case.case_id: case for case in dev_cases}
    if (pack_dir / "scripted-case.json").exists():
        scripted = GenerationInput.model_validate(read("scripted-case.json"))
        cases[scripted.case_id] = scripted
    return PackData(context=context, dev_cases=dev_cases, cases=cases,
                    context_sha256=context_sha256(pack_dir),
                    binding_sha256=_sha256_file(pack_dir / "physical-binding.json"))


# -- structure labels and leak rules -----------------------------------------------

def structure_label(case: GenerationInput) -> str:
    names = {entry.name for entry in case.allowed_inputs}
    text_output = any(need.format == "text" for need in case.output_needs)
    if text_output and "article_limit" in names and ("quarters" in names or "periods" in names):
        return "statement-news"
    if text_output and "article_limit" in names:
        return "news"
    symbols = [entry for entry in case.allowed_inputs if entry.name == "symbols"]
    if not text_output and len(symbols) == 1:
        count = len(_binding_values(symbols[0].binding))
        if count == 1:
            return "bars-one-symbol"
        if count == 2:
            return "bars-two-symbols"
    return "other"


def _location(path: tuple[Any, ...], steps: Any) -> str:
    """Where in an entry a value stands, as leak codes name it."""

    if not path:
        return "entry"
    head = path[0]
    if head == "case":
        if len(path) > 1 and path[1] in ("request", "allowed_inputs", "output_needs"):
            return str(path[1])
        return "case"
    if head == "steps" and len(path) > 1 and isinstance(path[1], int):
        index = path[1] + 1
        if isinstance(steps, list) and path[1] < len(steps) and isinstance(steps[path[1]], Mapping):
            raw = steps[path[1]].get("step_index")
            if type(raw) is int:
                index = raw
        part = path[2] if len(path) > 2 else None
        if part == "plan":
            return f"plan:s{index}"
        if part == "materialized":
            return f"materialized:s{index}"
        return f"step:s{index}"
    if head == "verification":
        return "verification"
    return "entry"


def _walk(value: Any, path: tuple[Any, ...] = ()):
    """Every string (dict keys included) and number of a JSON value, with its path."""

    if isinstance(value, Mapping):
        for key, item in value.items():
            yield path + (key,), str(key)
            yield from _walk(item, path + (key,))
    elif isinstance(value, (list, tuple)):
        for position, item in enumerate(value):
            yield from _walk(item, path + (position,))
    elif isinstance(value, (str, int, float)) and not isinstance(value, bool):
        yield path, value


def development_column_names(dev_cases: Sequence[GenerationInput], *,
                             context: ContextPackage) -> set[str]:
    """Leak rule L6's names: the column names a development request or the
    description of one of its output needs names, casefolded (DESIGN.md I.14 B,
    F-002).  Two kinds of token of those texts count:

    - an identifier with an underscore or a lower-to-upper case change
      (first_open, publishedDate);
    - every column name of the context package's schema (``context``, the
      pack's context.json) that occurs as a token, compared without case
      (revenue, summary, date).

    Other plain words of the text are not taken for column names, and the
    ``name`` of an output need is not added on its own."""

    schema = {column.name.casefold() for table in context.tables for column in table.columns}
    names: set[str] = set()
    for case in dev_cases:
        texts = [case.request] + [need.description for need in case.output_needs]
        for text in texts:
            for token in _IDENTIFIER_RE.findall(text):
                if "_" in token or re.search(r"[a-z][A-Z]", token):
                    names.add(token.casefold())
                elif token.casefold() in schema:
                    names.add(token.casefold())
    return names


def created_column_names(plan: Any) -> list[str]:
    """The column names a plan creates: derived columns, aggregate measures,
    rename targets, join aliases and missing flags, text-node output fields,
    and the names of the plan's outputs."""

    created: list[str] = []
    if not isinstance(plan, Mapping):
        return created
    created += [o.get("name") for o in plan.get("outputs") or [] if isinstance(o, Mapping)]
    for node in plan.get("nodes") or []:
        params = node.get("params") if isinstance(node, Mapping) else None
        if not isinstance(params, Mapping):
            continue
        op = params.get("op")
        if op == "derive":
            created += [c.get("name") for c in params.get("columns") or [] if isinstance(c, Mapping)]
        elif op == "aggregate":
            created += [m.get("name") for m in params.get("measures") or [] if isinstance(m, Mapping)]
        elif op == "project":
            created += list((params.get("rename") or {}).values())
        elif op == "join":
            created += list((params.get("right_aliases") or {}).values())
            created.append(params.get("missing_flag"))
        elif op in ("summarize", "synthesize"):
            created += [f.get("name") for f in params.get("output_fields") or []
                        if isinstance(f, Mapping)]
    return [name for name in created if isinstance(name, str)]


def longest_token_run(left: str, right: str) -> int:
    """The longest run of tokens (the store's tokenize) the two texts share."""

    from analytics_agent.learning.sqlite_store import tokenize

    a, b = tokenize(left), tokenize(right)
    best = 0
    previous = [0] * (len(b) + 1)
    for i in range(1, len(a) + 1):
        current = [0] * (len(b) + 1)
        for j in range(1, len(b) + 1):
            if a[i - 1] == b[j - 1]:
                current[j] = previous[j - 1] + 1
                best = max(best, current[j])
        previous = current
    return best


def leak_findings(entry: Mapping[str, Any], dev_cases: Sequence[GenerationInput], *,
                  context: ContextPackage) -> list[str]:
    """Leak rules L1, L2, L3, L5 and L6 on one entry of demonstrations.json.

    Codes are ``L<n>:<where>:<what>``, e.g. ``L1:request:AAPL`` or
    ``L2:plan:s1:2025-03-01``; an empty list means no finding.  The forbidden
    values come from ``dev_cases`` (cases.json of the development pack) and,
    for L6, from ``context`` (the pack's context package, whose schema names
    the columns):

    - L1: every value of a ``symbols`` binding, case-insensitively, delimited by
      characters that are not letters or digits (so ``aapl_news`` is found);
    - L2: every other binding literal as the exact string, and the
      ``YYYY-MM-DD`` date part of a date or timestamp literal; numbers by
      value; integers 0 to 100 and Q1 to Q4 exempt;
    - L3: a development case id, its short name (the id without ``dev-v02-``),
      or ``dev-v02-``, case-insensitively;
    - L5: the request equals a development request or shares a run of
      ``LEAK_TOKEN_RUN`` tokens with one;
    - L6: a column a plan creates, or a plan output, is named after a column a
      development request or the description of one of its output needs names:
      an identifier with an underscore or a lower-to-upper case change, or a
      column name of the context's schema, compared without case
      (``development_column_names``).
    """

    findings: list[str] = []

    def add(code: str) -> None:
        if code not in findings:
            findings.append(code)

    symbols: list[str] = []
    strings: list[str] = []
    numbers: list[float] = []
    for case in dev_cases:
        for entry_input in case.allowed_inputs:
            for value in _binding_values(entry_input.binding):
                if entry_input.name == "symbols" and isinstance(value, str):
                    if value not in symbols:
                        symbols.append(value)
                elif isinstance(value, bool) or value is None:
                    continue
                elif isinstance(value, (int, float)):
                    if not (isinstance(value, int) and value in EXEMPT_INTEGERS):
                        numbers.append(value)
                elif isinstance(value, str) and value not in EXEMPT_LABELS:
                    if value not in strings:
                        strings.append(value)
                    match = _DATE_PREFIX_RE.match(value)
                    if match and match.group(1) not in strings:
                        strings.append(match.group(1))
    identities: list[str] = []
    for case in dev_cases:
        identities.append(case.case_id)
        if case.case_id.startswith(DEV_CASE_PREFIX):
            identities.append(case.case_id[len(DEV_CASE_PREFIX):])
    identities.append(DEV_CASE_PREFIX)
    symbol_patterns = [(s, re.compile(r"(?<![A-Za-z0-9])" + re.escape(s) + r"(?![A-Za-z0-9])",
                                      re.IGNORECASE)) for s in symbols]
    number_patterns = [(n, re.compile(r"(?<![0-9.])" + re.escape(repr(n) if isinstance(n, float)
                                                                  else str(n)) + r"(?![0-9])"))
                       for n in numbers]
    steps = entry.get("steps") if isinstance(entry, Mapping) else None

    for path, value in _walk(entry):
        where = _location(path, steps)
        if isinstance(value, str):
            for symbol, pattern in symbol_patterns:
                if pattern.search(value):
                    add(f"L1:{where}:{symbol}")
            for literal in strings:
                if literal in value:
                    add(f"L2:{where}:{literal}")
            for number, pattern in number_patterns:
                if pattern.search(value):
                    add(f"L2:{where}:{number}")
            folded = value.casefold()
            for identity in identities:
                if identity.casefold() in folded:
                    add(f"L3:{where}:{identity}")
        else:
            for number in numbers:
                if value == number:
                    add(f"L2:{where}:{number}")

    case = entry.get("case") if isinstance(entry, Mapping) else None
    request = case.get("request") if isinstance(case, Mapping) else None
    if isinstance(request, str):
        for dev in dev_cases:
            if (request.strip() == dev.request.strip()
                    or longest_token_run(request, dev.request) >= LEAK_TOKEN_RUN):
                add(f"L5:request:{dev.case_id}")

    names = development_column_names(dev_cases, context=context)
    if isinstance(steps, list):
        for position, step in enumerate(steps):
            if not isinstance(step, Mapping):
                continue
            index = step.get("step_index") if type(step.get("step_index")) is int else position + 1
            for name in created_column_names(step.get("plan")):
                if name.casefold() in names:
                    add(f"L6:plan:s{index}:{name}")
    return findings


def line_break_findings(entry: Mapping[str, Any]) -> list[str]:
    """Characters that would break the block's one line, in every string of an
    entry that can reach the block: the request, every plan (keys included) and
    every materialized table.  Codes are ``<where>:U+XXXX``."""

    findings: list[str] = []
    steps = entry.get("steps") if isinstance(entry, Mapping) else None
    case = entry.get("case") if isinstance(entry, Mapping) else None
    parts: list[tuple[tuple[Any, ...], Any]] = []
    if isinstance(case, Mapping):
        parts.append((("case", "request"), case.get("request")))
    if isinstance(steps, list):
        for position, step in enumerate(steps):
            if isinstance(step, Mapping):
                parts.append((("steps", position, "plan"), step.get("plan")))
                parts.append((("steps", position, "materialized"), step.get("materialized")))
    for base, value in parts:
        for path, item in _walk(value, base):
            if not isinstance(item, str):
                continue
            for character in item:
                if is_line_breaking(character):
                    code = f"{_location(path, steps)}:U+{ord(character):04X}"
                    if code not in findings:
                        findings.append(code)
    return findings


# -- demonstrations as read from the store -------------------------------------------

@dataclass(frozen=True)
class DemoStep:
    step_index: int
    kind: str
    plan_json: str  # compact JSON in the authored key order
    table: str | None
    columns: tuple[str, ...]  # "name:type"
    rows: int | None


@dataclass(frozen=True)
class Demonstration:
    demo_id: str
    episode_id: str
    request: str
    structure: str | None
    steps: tuple[DemoStep, ...]


def _demo_steps(raw_steps: Any) -> tuple[DemoStep, ...]:
    """The steps of a demonstration episode; ValueError when malformed."""

    if not isinstance(raw_steps, list) or not 1 <= len(raw_steps) <= STEP_BUDGET:
        raise ValueError("steps")
    steps: list[DemoStep] = []
    for position, raw in enumerate(raw_steps, start=1):
        if not isinstance(raw, Mapping) or raw.get("step_index") != position \
                or type(raw.get("step_index")) is not int:
            raise ValueError("step_index")
        plan_json = raw.get("plan_json")
        if not isinstance(plan_json, str) or not isinstance(loads_strict(plan_json), dict):
            raise ValueError("plan_json")
        kind = raw.get("kind")
        materialized = raw.get("materialized")
        last = position == len(raw_steps)
        if not last:
            if kind != "continue" or not isinstance(materialized, Mapping):
                raise ValueError("continue")
            table = materialized.get("table")
            columns = materialized.get("columns")
            rows = materialized.get("rows")
            if (not isinstance(table, str) or not table or not isinstance(columns, list)
                    or not columns or type(rows) is not int):
                raise ValueError("materialized")
            names = []
            for column in columns:
                if (not isinstance(column, Mapping) or not isinstance(column.get("name"), str)
                        or not isinstance(column.get("type"), str)):
                    raise ValueError("column")
                names.append(f"{column['name']}:{column['type']}")
            steps.append(DemoStep(position, kind, plan_json, table, tuple(names), rows))
        else:
            if kind != "final":
                raise ValueError("final")
            steps.append(DemoStep(position, kind, plan_json, None, (), None))
    return tuple(steps)


def demonstration_from_episode(
    episode: Any,
    *,
    pack_case_ids: Any,
    pack_requests: Sequence[str],
    context_hash: str,
    query_text: str,
) -> tuple[Demonstration | None, str | None]:
    """The chain filter: the demonstration of an episode, or None and the first
    reason in this order: NOT_DEMONSTRATION, ATTRIBUTES_VERSION, NOT_VERIFIED,
    DEVELOPMENT_CASE, SAME_REQUEST, CONTEXT_MISMATCH, STEPS_MALFORMED."""

    attributes = episode.attributes if isinstance(episode.attributes, Mapping) else {}
    if attributes.get("kind") != DEMO_KIND:
        return None, "NOT_DEMONSTRATION"
    if attributes.get("attributes_version") != DEMO_ATTRIBUTES_VERSION:
        return None, "ATTRIBUTES_VERSION"
    verification = attributes.get("verification")
    if (attributes.get("verified") is not True or not isinstance(verification, Mapping)
            or verification.get("verified") is not True
            or verification.get("leak_check") != "ok"):
        return None, "NOT_VERIFIED"
    demo_id = attributes.get("demo_id")
    if (not isinstance(demo_id, str) or not DEMO_ID_RE.match(demo_id)
            or attributes.get("case_id") in pack_case_ids or episode.episode_id != demo_id):
        return None, "DEVELOPMENT_CASE"
    request = episode.request_text.strip()
    if request == query_text.strip() or request in {r.strip() for r in pack_requests}:
        return None, "SAME_REQUEST"
    if attributes.get("context_sha256") != context_hash:
        return None, "CONTEXT_MISMATCH"
    try:
        steps = _demo_steps(attributes.get("steps"))
    except Exception:
        return None, "STEPS_MALFORMED"
    structure = attributes.get("structure")
    return Demonstration(demo_id, episode.episode_id, episode.request_text,
                         structure if isinstance(structure, str) else None, steps), None


# -- the ranking process (chain9-rank/v1) --------------------------------------------

@dataclass(frozen=True)
class RankerSpec:
    """One ranking process: the interpreter, the script, its options and a
    directory it may write into.  The name is the ``--memory-ranker`` value."""

    name: str
    python: str
    script: str
    options: Mapping[str, str]
    workdir: str

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not RANKER_NAME_RE.fullmatch(self.name):
            raise ValueError("ranker name")
        for field_name in ("python", "script", "workdir"):
            value = getattr(self, field_name)
            if not isinstance(value, str) or not value:
                raise ValueError(f"ranker {field_name}")
        if not isinstance(self.options, Mapping):
            raise ValueError("ranker options")
        for key, value in self.options.items():
            if not isinstance(key, str) or not key or not isinstance(value, str):
                raise ValueError("ranker option")


@dataclass(frozen=True)
class RankerAnswer:
    """A validated answer of the protocol: per query id the items as
    (episode id, score or None, detail or None), and the backend object."""

    rankings: Mapping[str, tuple[tuple[str, float | None, Mapping[str, float] | None], ...]]
    backend: Mapping[str, Any]
    seconds: float


def ranker_environment(workdir: Path | str) -> dict[str, str]:
    """The environment of 4.4, and nothing of the caller's, for the ranking process."""

    work = str(workdir)
    proxy = "http://127.0.0.1:9"
    return {
        "PATH": "/usr/bin:/bin",
        "HOME": work,
        "TMPDIR": f"{work}/tmp",
        "LANG": "C",
        "MEM0_TELEMETRY": "false",
        "MEM0_DIR": f"{work}/mem0",
        "HF_HOME": f"{work}/hf",
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "HF_HUB_DISABLE_TELEMETRY": "1",
        "LANGSMITH_TRACING": "false",
        "LANGSMITH_TRACING_V2": "false",
        "LANGCHAIN_TRACING": "false",
        "LANGCHAIN_TRACING_V2": "false",
        "DO_NOT_TRACK": "1",
        "TOKENIZERS_PARALLELISM": "false",
        "OMP_NUM_THREADS": "1",
        "HTTP_PROXY": proxy,
        "http_proxy": proxy,
        "HTTPS_PROXY": proxy,
        "https_proxy": proxy,
        "ALL_PROXY": proxy,
        "all_proxy": proxy,
        "NO_PROXY": "",
        "no_proxy": "",
    }


def _write_ranker_stderr(workdir: Path, number: int, data: bytes | None) -> None:
    try:
        path = Path(workdir) / f"ranker-{number}.stderr"
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as handle:
            handle.write(data or b"")
    except Exception:
        pass


def _utf8_text(value: Any) -> bool:
    """A string a UTF-8 record can hold; a lone surrogate from an escape cannot."""

    if not isinstance(value, str):
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _rank_number(value: Any) -> bool:
    """A JSON number the records can keep and the score lines can print: an int
    or float whose float value is finite (a 401-digit integer is not)."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return False
    return math.isfinite(number)


def _ranker_backend_ok(value: Any) -> bool:
    if isinstance(value, bool):
        return True
    if isinstance(value, str):
        return _utf8_text(value)
    return _rank_number(value)


def _ranker_program(value: str) -> str:
    """An interpreter or script path made absolute against the caller's
    directory; a bare name (no separator) is left for the child's PATH lookup.
    The ranking process runs in its own working directory, so a relative path
    must not be resolved from there."""

    if not value:
        return value
    if os.path.isabs(value):
        return value
    if os.sep in value:
        return os.path.join(os.getcwd(), value)
    return value


def _check_ranker_answer(payload: Mapping[str, Any], items: Sequence[tuple[str, str]],
                         queries: Sequence[tuple[str, str]], seconds: float
                         ) -> tuple[RankerAnswer | None, str | None]:
    """Check an answer against 4.3 in full; the answer or the failure reason.
    Never raises: a shape the checks cannot read is BAD_SHAPE."""

    try:
        if payload.get("version") != RANK_PROTOCOL_VERSION:
            return None, "BAD_VERSION"
        item_ids = [item_id for item_id, _text in items]
        item_set = set(item_ids)
        query_ids = [query_id for query_id, _text in queries]
        query_set = set(query_ids)
        raw_rankings = payload.get("rankings")
        if not isinstance(raw_rankings, Mapping):
            return None, "BAD_SHAPE"
        if set(raw_rankings) != query_set:
            return None, "QUERY_IDS"
        rankings: dict[str, tuple[tuple[str, float | None, Mapping[str, float] | None], ...]] = {}
        for query_id in query_ids:
            entries = raw_rankings[query_id]
            if not isinstance(entries, list):
                return None, "BAD_SHAPE"
            parsed: list[tuple[str, float | None, Mapping[str, float] | None]] = []
            for entry in entries:
                if not isinstance(entry, Mapping) or set(entry) - {"id", "score", "detail"}:
                    return None, "BAD_SHAPE"
                if "id" not in entry or "score" not in entry:
                    return None, "BAD_SHAPE"
                episode_id = entry["id"]
                if not isinstance(episode_id, str):
                    return None, "BAD_SHAPE"
                score = entry["score"]
                if score is not None and not _rank_number(score):
                    return None, "BAD_SCORE"
                detail = None
                if "detail" in entry:
                    # An explicit null is not an absent detail: the key was given
                    # and its shape is checked like any other value.
                    detail = entry["detail"]
                    if not isinstance(detail, Mapping) or len(detail) > RANKER_DETAIL_KEYS:
                        return None, "BAD_SHAPE"
                    for key, value in detail.items():
                        if not _utf8_text(key) or not _rank_number(value):
                            return None, "BAD_SHAPE"
                    detail = dict(detail)
                parsed.append((episode_id, score, detail))
            ranking_ids = [episode_id for episode_id, _score, _detail in parsed]
            if len(ranking_ids) != len(item_ids) or set(ranking_ids) != item_set:
                return None, "ITEM_IDS"
            rankings[query_id] = tuple(parsed)
        backend = payload.get("backend")
        if not isinstance(backend, Mapping):
            return None, "BAD_BACKEND"
        for key, value in backend.items():
            if not _utf8_text(key) or not _ranker_backend_ok(value):
                return None, "BAD_BACKEND"
        try:
            compact = json.dumps(dict(backend), ensure_ascii=False, separators=(",", ":"),
                                 allow_nan=False)
            size = len(compact.encode("utf-8"))
        except Exception:
            return None, "BAD_BACKEND"
        if size > RANKER_BACKEND_MAX_BYTES:
            return None, "BAD_BACKEND"
        return RankerAnswer(rankings, dict(backend), seconds), None
    except Exception:
        return None, "BAD_SHAPE"


def run_ranker(spec: RankerSpec, items: Sequence[tuple[str, str]],
               queries: Sequence[tuple[str, str]], *, number: int | None = None
               ) -> tuple[RankerAnswer | None, str | None, float]:
    """Run the ranking process once.  Returns the answer or one failure reason,
    and the seconds the call took; it never raises.  The reason is one of
    SPAWN, TIMEOUT, EXIT_<code>, OUTPUT_TOO_LARGE, NOT_JSON, BAD_SHAPE,
    BAD_VERSION, QUERY_IDS, ITEM_IDS, BAD_SCORE, BAD_BACKEND.  The process's
    standard error goes to workdir/ranker-<n>.stderr: n is ``number`` when the
    caller knows its start (open_and_choose and build_store pass the call's
    place from 1); without it the files already there are counted."""

    try:
        workdir = Path(spec.workdir).resolve()
        workdir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(workdir, 0o700)
        (workdir / "tmp").mkdir(mode=0o700, exist_ok=True)
        os.chmod(workdir / "tmp", 0o700)
        request = {
            "version": RANK_PROTOCOL_VERSION,
            "items": [{"id": item_id, "text": text} for item_id, text in items],
            "queries": [{"id": query_id, "text": text} for query_id, text in queries],
            "options": dict(spec.options),
        }
        stdin = json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except Exception:
        return None, "SPAWN", 0.0
    if number is None:
        try:
            number = 1 + len(list(workdir.glob("ranker-*.stderr")))
        except Exception:
            number = 1
    started = time.monotonic()
    try:
        completed = subprocess.run(
            [_ranker_program(spec.python), "-I", "-X", "utf8", "-B",
             _ranker_program(spec.script)],
            input=stdin, cwd=str(workdir), env=ranker_environment(workdir),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=RANKER_TIMEOUT_SECONDS,
            check=False)
    except subprocess.TimeoutExpired as exc:
        seconds = time.monotonic() - started
        _write_ranker_stderr(workdir, number,
                             exc.stderr if isinstance(exc.stderr, (bytes, bytearray)) else None)
        return None, "TIMEOUT", seconds
    except Exception:
        return None, "SPAWN", time.monotonic() - started
    seconds = time.monotonic() - started
    _write_ranker_stderr(workdir, number, completed.stderr)
    if completed.returncode != 0:
        return None, f"EXIT_{completed.returncode}", seconds
    stdout = completed.stdout if isinstance(completed.stdout, (bytes, bytearray)) else b""
    if len(stdout) > RANKER_OUTPUT_MAX_BYTES:
        return None, "OUTPUT_TOO_LARGE", seconds
    try:
        payload = json.loads(bytes(stdout).decode("utf-8"))
    except Exception:
        return None, "NOT_JSON", seconds
    if not isinstance(payload, Mapping):
        return None, "BAD_SHAPE", seconds
    answer, reason = _check_ranker_answer(payload, items, queries, seconds)
    return answer, reason, seconds


def ranker_record(spec: RankerSpec, calls: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """The ``ranker`` key of memory.json and pool.json, with its calls."""

    try:
        script_sha256 = _sha256_file(Path(_ranker_program(spec.script)))
    except Exception:
        script_sha256 = None
    return {
        "name": spec.name,
        "protocol": RANK_PROTOCOL_VERSION,
        "python": spec.python,
        "script": spec.script,
        "script_sha256": script_sha256,
        "options": dict(spec.options),
        "calls": [dict(call) for call in calls],
    }


# -- choices -------------------------------------------------------------------------

@dataclass(frozen=True)
class MemoryChoice:
    trajectory_id: str
    status: str  # chosen | no_example
    reason: str | None
    demonstration: Demonstration | None = None
    score: float | None = None
    matched: int | None = None
    union: int | None = None
    candidates: int = 0
    filtered: tuple[tuple[str, str], ...] = ()
    ranking: tuple[tuple[str, int | None, int | None, float], ...] = ()
    details: tuple[tuple[str, Mapping[str, float]], ...] = ()
    # Part A: the case's structure label, set only when the switch is on.
    structure: str | None = None

    @classmethod
    def missing(cls, trajectory_id: str) -> "MemoryChoice":
        return cls(trajectory_id, "no_example", "NOT_CHOSEN")

    @classmethod
    def none(cls, trajectory_id: str, reason: str, **fields: Any) -> "MemoryChoice":
        return cls(trajectory_id, "no_example", reason, **fields)

    def record(self) -> dict[str, Any]:
        demo = self.demonstration
        detail_by_id = dict(self.details)
        ranking = []
        for episode_id, matched, union, score in self.ranking:
            entry: dict[str, Any] = {"episode_id": episode_id, "matched": matched,
                                     "union": union, "score": score}
            if episode_id in detail_by_id:
                entry["detail"] = dict(detail_by_id[episode_id])
            ranking.append(entry)
        value = {
            "version": MEMORY_VERSION,
            "status": self.status,
            "reason": self.reason,
            "episode_id": demo.episode_id if demo is not None else None,
            "score": self.score,
            "matched": self.matched,
            "union": self.union,
            "steps_in_example": len(demo.steps) if demo is not None else None,
            "candidates": self.candidates,
            "filtered": [{"episode_id": e, "reason": r} for e, r in self.filtered],
            "ranking": ranking,
        }
        # Part A: the key appears only when the same-structure switch is on.
        if self.structure is not None:
            value["structure"] = self.structure
        return value


@dataclass(frozen=True)
class MemoryStart:
    store_path: str
    store_status: str  # read | missing | failed
    store_reason: str | None
    store_sha256_before: str | None
    store_sha256_after: str | None
    episodes_in_scope: int | None
    context_sha256: str | None
    choices: Mapping[str, MemoryChoice] = field(default_factory=dict)
    version: str = MEMORY_VERSION
    ranker: Mapping[str, Any] | None = None
    # Part A: true only when the same-structure switch was given.
    same_structure: bool = False

    def record(self) -> dict[str, Any]:
        value = {
            "version": self.version,
            "store_path": self.store_path,
            "store_status": self.store_status,
            "store_reason": self.store_reason,
            "store_sha256_before": self.store_sha256_before,
            "store_sha256_after": self.store_sha256_after,
            "episodes_in_scope": self.episodes_in_scope,
            "context_sha256": self.context_sha256,
            "choices": {tid: choice.record() for tid, choice in self.choices.items()},
        }
        # The key appears only when a ranking process was given (design 3.6).
        if self.ranker is not None:
            value["ranker"] = dict(self.ranker)
        # Part A: the key appears only when the switch is on.
        if self.same_structure:
            value["same_structure"] = True
        return value

    def lines(self) -> list[str]:
        if self.store_status == "read":
            before = (self.store_sha256_before or "-")[:16]
            after = (self.store_sha256_after or "-")[:16]
            same = (f"store sha256 {before} before and after" if before == after
                    else f"store sha256 {before} before, {after} after")
            count = "unknown" if self.episodes_in_scope is None else str(self.episodes_in_scope)
            head = f"chain-adapter memory on: store read, {count} episodes in scope, {same}"
            if self.store_reason:
                head += f" ({self.store_reason})"
        else:
            head = f"chain-adapter memory on: store {self.store_status} ({self.store_reason})"
        # Part A: the switch is named only when it is on.
        if self.same_structure:
            head += ", same structure"
        lines = [head]
        ranker_name = None if self.ranker is None else str(self.ranker.get("name"))
        if self.ranker is not None:
            for call in self.ranker.get("calls") or ():
                if call.get("status") == "ok":
                    lines.append(
                        f"chain-adapter memory: ranker {ranker_name} ok, {call.get('items')} items, "
                        f"{call.get('queries')} queries, {float(call.get('seconds') or 0.0):.3f} s")
                else:
                    lines.append(f"chain-adapter memory: ranker {ranker_name} failed "
                                 f"({call.get('reason')})")
        for tid, choice in self.choices.items():
            if choice.status == "chosen" and choice.demonstration is not None:
                if ranker_name is None:
                    lines.append(
                        f"chain-adapter memory: {tid} example {choice.demonstration.demo_id} "
                        f"(score {choice.score:.6f}, {choice.matched} of {choice.union} tokens, "
                        f"{choice.candidates} candidates, {len(choice.filtered)} filtered)")
                else:
                    lines.append(
                        f"chain-adapter memory: {tid} example {choice.demonstration.demo_id} "
                        f"(score {choice.score:.6f} by {ranker_name}, "
                        f"{choice.candidates} candidates, {len(choice.filtered)} filtered)")
            else:
                lines.append(f"chain-adapter memory: {tid} no example ({choice.reason})")
        return lines


def _choose(store: Any, trajectory_id: str, case: GenerationInput, *, context: ContextPackage,
            pack_case_ids: Any, pack_requests: Sequence[str], context_hash: str,
            filter_query_text: str,
            ranked: Sequence[tuple[Any, float | None, Mapping[str, float] | None]] | None = None,
            structure: str | None = None,
            ) -> MemoryChoice:
    """One retrieval and the chain filter; exceptions other than the two named
    steps propagate to the caller, which records MEMORY_INTERNAL_ERROR.

    ``ranked`` is a ranking process's answer for this trajectory: the eligible
    episodes as (episode, score or None, detail or None) in the answer's order.
    With it the store is not read and ``matched`` and ``union`` stay None.

    ``structure`` is the case's structure label when Part A's switch is on: a
    candidate that passes the chain filter but whose demonstration has another
    structure is filtered with OTHER_STRUCTURE, and a case labelled other never
    gets an example.  None means today's behaviour."""

    from analytics_agent.learning import MemoryQuery
    from analytics_agent.learning.sqlite_store import tokenize

    def refused_by_structure(demo: Demonstration) -> bool:
        if structure is None:
            return False
        return structure == "other" or demo.structure != structure

    if ranked is not None:
        scored = [(episode, score) for episode, score, _detail in ranked if score is not None]
        scored.sort(key=lambda pair: (-pair[1], pair[0].episode_id))
        kept = scored[:RANKING_KEPT]
        ranking = tuple((episode.episode_id, None, None, score) for episode, score in kept)
        detail_by_id = {episode.episode_id: detail for episode, _score, detail in ranked
                        if detail is not None}
        details = tuple((episode.episode_id, detail_by_id[episode.episode_id])
                        for episode, _score in kept if episode.episode_id in detail_by_id)
        if not scored:
            reason = "NO_SAME_STRUCTURE" if structure == "other" else "NO_MATCH"
            return MemoryChoice.none(trajectory_id, reason, ranking=ranking,
                                     structure=structure)
        filtered: list[tuple[str, str]] = []
        refused_structure = False
        for episode, score in scored:
            demo, reason = demonstration_from_episode(
                episode, pack_case_ids=pack_case_ids, pack_requests=pack_requests,
                context_hash=context_hash, query_text=filter_query_text)
            if demo is None:
                filtered.append((episode.episode_id, str(reason)))
                continue
            if refused_by_structure(demo):
                filtered.append((episode.episode_id, "OTHER_STRUCTURE"))
                refused_structure = True
                continue
            return MemoryChoice(trajectory_id, "chosen", None, demo, score, None, None,
                                len(scored), tuple(filtered), ranking, details, structure)
        reason = "NO_SAME_STRUCTURE" if refused_structure else "NO_DEMONSTRATION"
        return MemoryChoice.none(trajectory_id, reason, candidates=len(scored),
                                 filtered=tuple(filtered), ranking=ranking, details=details,
                                 structure=structure)

    try:
        query = MemoryQuery(query_text=case.request, tenant_id=MEMORY_TENANT,
                            privacy_scope=privacy_scope(case),
                            catalog_version=catalog_version(context),
                            disposition="generate", limit=MEMORY_RETRIEVE_LIMIT)
    except Exception as exc:
        return MemoryChoice.none(trajectory_id, f"QUERY_INVALID:{type(exc).__name__}",
                                 structure=structure)
    try:
        items = list(store.retrieve(query))
    except Exception as exc:
        return MemoryChoice.none(trajectory_id, f"RETRIEVE_FAILED:{type(exc).__name__}",
                                 structure=structure)
    query_tokens = frozenset(tokenize(case.request))
    scored = []
    for item in items:
        matched = len(item.matched_tokens)
        union = len(query_tokens | frozenset(tokenize(item.episode.retrieval_text)))
        if union == 0 or matched / union != item.score:
            # Not a bare assert: the check must hold under python -O too.
            raise AssertionError("the store's score is not matched/union")
        scored.append((item, matched, union))
    ranking = tuple((item.episode.episode_id, m, u, item.score)
                    for item, m, u in scored[:RANKING_KEPT])
    if not scored:
        reason = "NO_SAME_STRUCTURE" if structure == "other" else "NO_MATCH"
        return MemoryChoice.none(trajectory_id, reason, ranking=ranking,
                                 structure=structure)
    filtered = []
    refused_structure = False
    for item, matched, union in scored:
        demo, reason = demonstration_from_episode(
            item.episode, pack_case_ids=pack_case_ids, pack_requests=pack_requests,
            context_hash=context_hash, query_text=filter_query_text)
        if demo is None:
            filtered.append((item.episode.episode_id, str(reason)))
            continue
        if refused_by_structure(demo):
            filtered.append((item.episode.episode_id, "OTHER_STRUCTURE"))
            refused_structure = True
            continue
        return MemoryChoice(trajectory_id, "chosen", None, demo, item.score, matched, union,
                            len(scored), tuple(filtered), ranking, (), structure)
    reason = "NO_SAME_STRUCTURE" if refused_structure else "NO_DEMONSTRATION"
    return MemoryChoice.none(trajectory_id, reason, candidates=len(scored),
                             filtered=tuple(filtered), ranking=ranking, structure=structure)

def open_and_choose(
    store_path: Path | str,
    *,
    context: ContextPackage,
    pack_cases: Mapping[str, GenerationInput],
    pack_dir: Path | str,
    cases_by_trajectory: Mapping[str, GenerationInput],
    ranker: RankerSpec | None = None,
    same_structure: bool = False,
) -> MemoryStart:
    """Open the store, choose at most one demonstration per trajectory (in the
    mapping's order), close the store.  With a ranker the choice comes from one
    call of the ranking process per privacy scope, in sorted scope order, and
    the store is read for its eligible episodes only; a failed call gives every
    trajectory of its scope "no example" with RANKER_FAILED:<reason>.
    With ``same_structure`` only a demonstration whose structure equals the
    case's label is chosen (Part A).  Never raises: every failure gives each
    trajectory still open "no example" with the reason."""

    trajectory_ids = list(cases_by_trajectory)
    calls: list[dict[str, Any]] = []
    labels = ({tid: structure_label(cases_by_trajectory[tid]) for tid in trajectory_ids}
              if same_structure else {})

    def finish(status: str, reason: str, *, before: str | None = None,
               after: str | None = None, context_hash: str | None = None,
               in_scope: int | None = None,
               choices: Mapping[str, MemoryChoice] | None = None) -> MemoryStart:
        chosen = dict(choices or {})
        for tid in trajectory_ids:
            if tid not in chosen:
                chosen[tid] = MemoryChoice.none(tid, reason, structure=labels.get(tid))
        ordered = {tid: chosen[tid] for tid in trajectory_ids}
        record = None if ranker is None else ranker_record(ranker, calls)
        return MemoryStart(str(store_path), status, reason, before, after, in_scope,
                           context_hash, ordered, ranker=record,
                           same_structure=same_structure)

    try:
        path = Path(store_path)
        try:
            import analytics_agent.learning  # noqa: F401
            from analytics_agent.learning import SQLiteMemoryStore
        except Exception as exc:
            return finish("failed", f"MEMORY_IMPORT_FAILED:{type(exc).__name__}")
        # Checked first: SQLiteMemoryStore creates a missing file.
        if not path.is_file():
            return finish("missing", "STORE_MISSING")
        try:
            data = path.read_bytes()
            before = _sha256_bytes(data)
        except Exception as exc:
            return finish("failed", f"STORE_UNREADABLE:{type(exc).__name__}")
        if data[:16] != SQLITE_HEADER:
            return finish("failed", "STORE_NOT_SQLITE", before=before)
        try:
            context_hash = context_sha256(Path(pack_dir))
        except Exception as exc:
            return finish("failed", f"CONTEXT_UNREADABLE:{type(exc).__name__}", before=before)
        try:
            store = SQLiteMemoryStore(str(path))
        except Exception as exc:
            return finish("failed", f"STORE_OPEN_FAILED:{type(exc).__name__}", before=before,
                          context_hash=context_hash)
        choices: dict[str, MemoryChoice] = {}
        in_scope: int | None = None
        store_reason: str | None = None
        pack_case_ids = frozenset(pack_cases)
        pack_requests = [case.request for case in pack_cases.values()]
        try:
            scopes: list[str] = []
            try:
                scopes = sorted({privacy_scope(case) for case in cases_by_trajectory.values()})
                in_scope = sum(store.count_episodes(
                    tenant_id=MEMORY_TENANT, privacy_scope=scope,
                    catalog_version=catalog_version(context)) for scope in scopes)
            except Exception as exc:
                in_scope = None
                store_reason = f"STORE_COUNT_FAILED:{type(exc).__name__}"
            if ranker is None:
                for tid in trajectory_ids:
                    try:
                        choices[tid] = _choose(
                            store, tid, cases_by_trajectory[tid], context=context,
                            pack_case_ids=pack_case_ids, pack_requests=pack_requests,
                            context_hash=context_hash,
                            filter_query_text=cases_by_trajectory[tid].request,
                            structure=labels.get(tid))
                    except Exception as exc:
                        choices[tid] = MemoryChoice.none(
                            tid, f"MEMORY_INTERNAL_ERROR:{type(exc).__name__}",
                            structure=labels.get(tid))
            else:
                ranked: dict[str, tuple[tuple[Any, float | None,
                                              Mapping[str, float] | None], ...]] = {}
                episodes: dict[str, Any] = {}
                for scope in scopes:
                    tids = [tid for tid in trajectory_ids
                            if privacy_scope(cases_by_trajectory[tid]) == scope]
                    eligible = eligible_episodes(path, context=context, scope=scope)
                    for episode in eligible:
                        episodes[episode.episode_id] = episode
                    items = [(episode.episode_id, episode.retrieval_text)
                             for episode in eligible]
                    queries = [(tid, cases_by_trajectory[tid].request) for tid in tids]
                    answer, reason, seconds = run_ranker(ranker, items, queries,
                                                          number=len(calls) + 1)
                    calls.append({
                        "scope": scope,
                        "status": "ok" if answer is not None else "failed",
                        "reason": reason,
                        "seconds": seconds,
                        "items": len(items),
                        "queries": len(queries),
                        "backend": None if answer is None else dict(answer.backend),
                    })
                    if answer is None:
                        for tid in tids:
                            choices[tid] = MemoryChoice.none(tid, f"RANKER_FAILED:{reason}",
                                                             structure=labels.get(tid))
                    else:
                        for tid in tids:
                            ranked[tid] = tuple(
                                (episodes[item_id], score, detail)
                                for item_id, score, detail in answer.rankings[tid])
                for tid in trajectory_ids:
                    if tid in choices:
                        continue
                    try:
                        choices[tid] = _choose(
                            store, tid, cases_by_trajectory[tid], context=context,
                            pack_case_ids=pack_case_ids, pack_requests=pack_requests,
                            context_hash=context_hash,
                            filter_query_text=cases_by_trajectory[tid].request,
                            ranked=ranked[tid], structure=labels.get(tid))
                    except Exception as exc:
                        choices[tid] = MemoryChoice.none(
                            tid, f"MEMORY_INTERNAL_ERROR:{type(exc).__name__}",
                            structure=labels.get(tid))
        finally:
            try:
                store.close()
            except Exception:
                pass
        try:
            after = _sha256_file(path)
        except Exception:
            after = None
        start = finish("read", "MEMORY_INTERNAL_ERROR:Unknown", before=before, after=after,
                       context_hash=context_hash, in_scope=in_scope, choices=choices)
        return MemoryStart(start.store_path, "read", store_reason, before, after, in_scope,
                           context_hash, start.choices, ranker=start.ranker,
                           same_structure=same_structure)
    except Exception as exc:
        return finish("failed", f"MEMORY_INTERNAL_ERROR:{type(exc).__name__}")


def write_memory_start(record_dir: Path, start: MemoryStart) -> None:
    """record_dir/memory.json: sort_keys, indent 2, mode 0600, temp file and os.replace."""

    _write_json(Path(record_dir) / "memory.json", start.record())


# -- the block -------------------------------------------------------------------------

def render_block(demo: Demonstration, step_index: int) -> tuple[str, int]:
    """The block for step ``step_index`` of the plan being written: the
    demonstration's step j = min(k, n), with the tables its earlier steps
    materialized.  Returns the one-line text and j."""

    if type(step_index) is not int or step_index < 1:
        raise ValueError("step_index must be a positive integer")
    count = len(demo.steps)
    if count < 1:
        raise ValueError("a demonstration has at least one step")
    shown = min(step_index, count)
    earlier = [
        {"step": step.step_index, "table": step.table, "columns": list(step.columns),
         "rows": step.rows}
        for step in demo.steps[:shown - 1]
    ]
    value = {
        "purpose": BLOCK_PURPOSE,
        "request": demo.request,
        "steps_in_example": count,
        "shown_step": shown,
        "earlier_steps": earlier,
        "step_plan": json.loads(demo.steps[shown - 1].plan_json),
    }
    text = _compact(value)
    if any(is_line_breaking(character) for character in text):
        raise ValueError("the block is not one line")
    return text, shown


def added_bytes(text: str) -> int:
    return len(text.encode("utf-8")) + BLOCK_OVERHEAD_BYTES


def block_for_step(choice: MemoryChoice, step_index: int) -> tuple[str | None, dict[str, Any]]:
    """The block for one step (or None) and the step's ``memory`` record. Never raises."""

    record: dict[str, Any] = {
        "version": MEMORY_VERSION, "status": "no_example", "reason": None,
        "episode_id": None, "score": None, "matched": None, "union": None,
        "steps_in_example": None, "shown_step": None, "block_sha256": None,
        "block_bytes": None, "added_bytes": None,
    }
    try:
        demo = choice.demonstration
        if choice.status != "chosen" or demo is None:
            record["reason"] = choice.reason or "NOT_CHOSEN"
            return None, record
        record.update(episode_id=demo.episode_id, score=choice.score, matched=choice.matched,
                      union=choice.union, steps_in_example=len(demo.steps))
        try:
            text, shown = render_block(demo, step_index)
        except Exception as exc:
            record.update(status="render_failed", reason=type(exc).__name__)
            return None, record
        size = len(text.encode("utf-8"))
        record.update(shown_step=shown, block_bytes=size, added_bytes=size + BLOCK_OVERHEAD_BYTES)
        if size + BLOCK_OVERHEAD_BYTES > MEMORY_BLOCK_MAX_BYTES:
            record.update(status="over_limit", reason="OVER_LIMIT")
            return None, record
        record.update(status="used", reason=None, block_sha256=_sha256_text(text))
        return text, record
    except Exception as exc:  # pragma: no cover - defensive: the serving path must not fail
        record.update(status="render_failed", reason=type(exc).__name__, block_sha256=None)
        return None, record


# -- store read-back (plain SQL, read-only) ------------------------------------------

def _read_only(store_path: Path):
    import sqlite3

    uri = Path(store_path).resolve().as_uri() + "?mode=ro"
    return sqlite3.connect(uri, uri=True)


def store_payloads(store_path: Path, where: str = "", params: tuple = ()) -> list[tuple[str, str]]:
    """(episode_id, payload_json) of the stored episodes in episode_id order."""

    connection = _read_only(store_path)
    try:
        rows = connection.execute(
            "SELECT episode_id, payload_json FROM learning_episodes "
            + (f"WHERE {where} " if where else "") + "ORDER BY episode_id", params).fetchall()
    finally:
        connection.close()
    return [(str(a), str(b)) for a, b in rows]


def eligible_episodes(store_path: Path, *, context: ContextPackage,
                      scope: str | None = None) -> list[Any]:
    """The episodes ``SQLiteMemoryStore.retrieve`` may score, in episode_id order.

    The conditions are the store's: tenant, catalog version, disposition
    generate, split train, retrieval eligible, and the privacy scope when one is
    given.  Unlike ``retrieve`` it does not drop episodes that share no token
    with a query: a ranking process ranks all of them and answers null."""

    from analytics_agent.learning import LearningEpisode

    clauses = ["tenant_id = ?", "catalog_version = ?", "disposition = ?",
               "split = 'train'", "retrieval_eligible = 1"]
    params: list[Any] = [MEMORY_TENANT, catalog_version(context), "generate"]
    if scope is not None:
        clauses.insert(1, "privacy_scope = ?")
        params.insert(1, scope)
    rows = store_payloads(store_path, " AND ".join(clauses), tuple(params))
    return [LearningEpisode.from_dict(json.loads(payload)) for _episode_id, payload in rows]


def episodes_sha256(store_path: Path) -> str:
    """sha256 over the episodes' payload_json in episode_id order, one per line.

    It depends on the stored content only, not on the file's bytes (SQLite's
    header records the library version), so it compares between machines."""
    return _sha256_text("\n".join(payload for _, payload in store_payloads(store_path)))


# -- the pool build ------------------------------------------------------------------

def demonstration_episode(entry: Mapping[str, Any], case: GenerationInput, *, context_id: str,
                          context_hash: str, binding_hash: str, demonstrations_hash: str) -> Any:
    """One demonstration as a train, retrieval-eligible LearningEpisode."""

    from analytics_agent.learning import LearningEpisode

    pool = entry["pool"]
    steps = []
    for step in entry["steps"]:
        materialized = step.get("materialized")
        steps.append({
            "step_index": step["step_index"],
            "kind": step["kind"],
            "plan_json": _compact(step["plan"]),
            "plan_sha256": step["plan_sha256"],
            "materialized": None if materialized is None else {
                "table": materialized["table"],
                "columns": [{"name": c["name"], "type": c["type"], "nullable": c["nullable"]}
                            for c in materialized["columns"]],
                "rows": materialized["rows"],
            },
        })
    attributes = {
        "kind": DEMO_KIND,
        "attributes_version": DEMO_ATTRIBUTES_VERSION,
        "demo_id": entry["demo_id"],
        "case_id": case.case_id,
        "structure": entry["structure"],
        "context_sha256": context_hash,
        "binding_sha256": binding_hash,
        "demonstrations_sha256": demonstrations_hash,
        "verified": True,
        "verification": dict(entry["verification"]),
        "source_attribution": case.source_attribution,
        "steps": steps,
    }
    return LearningEpisode(
        episode_id=entry["demo_id"],
        tenant_id=MEMORY_TENANT,
        privacy_scope=privacy_scope(case),
        catalog_version=context_id,
        split=pool["split"],
        disposition="generate",
        retrieval_eligible=pool["retrieval_eligible"],
        request_text=case.request,
        request_hash=_sha256_text(case.request),
        error_types=(),
        outcome_ref=f"demonstrations.json#{entry['demo_id']}",
        created_at=entry["verification"]["checked_at"],
        attributes=attributes,
    )


def _parse_freeze(text: str) -> str | None:
    for line in text.splitlines():
        parts = line.split()
        if parts:
            if len(parts) == 2 and re.fullmatch(r"[0-9a-f]{64}", parts[0]) \
                    and parts[1].lstrip("*") == "demonstrations.json":
                return parts[0]
            return None
    return None


def _aware_iso(text: Any) -> bool:
    if not isinstance(text, str):
        return False
    try:
        return datetime.fromisoformat(text).tzinfo is not None
    except ValueError:
        return False


def build_store(
    demonstrations_path: Path | str,
    freeze_path: Path | str,
    pack_dir: Path | str,
    store_path: Path | str,
    expect: int = 4,
    ranker: RankerSpec | None = None,
    same_structure: bool = False,
    demonstrations_sha256: str | None = None,
) -> tuple[bool, dict[str, Any], list[str]]:
    """The pool build: check the demonstrations data, write the store, read it
    back and query every development request.  Returns (ok, record, marker
    lines); on the first failure the record has ok false, one
    ``MEMORY_STORE_FAIL`` line ends the lines, and only files this call
    created are removed.  With a ranker the self-retrieval check and the table
    of development requests are made through one call of the ranking process.
    ``same_structure`` makes the development-request table follow Part A's
    switch.  ``demonstrations_sha256`` refuses a demonstrations file with
    another sha256 (Part B)."""

    demonstrations_path, freeze_path = Path(demonstrations_path), Path(freeze_path)
    pack_dir, store_path = Path(pack_dir), Path(store_path)
    temporary = store_path.with_name(store_path.name + ".tmp")
    created: list[Path] = []
    lines: list[str] = []
    record: dict[str, Any] = {
        "version": POOL_RECORD_VERSION, "ok": False, "reason": None,
        "python": sys.version, "sqlite_version": None,
        "demonstrations_sha256": None, "freeze_match": None, "context_sha256": None,
        "demos": None, "episode_ids": [], "eligible": None, "dev_eligible": None,
        "self_retrieval": {}, "blocks": {}, "dev_queries": {},
        "episodes_sha256": None, "content_sha256": None, "store_sha256": None,
    }
    ranker_calls: list[dict[str, Any]] = []
    if ranker is not None:
        record["ranker"] = ranker_record(ranker, ranker_calls)
    ranked: dict[str, tuple[tuple[Any, float | None, Mapping[str, float] | None], ...]] = {}

    def fail(reason: str, detail: str | None = None) -> tuple[bool, dict[str, Any], list[str]]:
        text = reason if not detail else f"{reason} {detail}"
        lines.append(f"MEMORY_STORE_FAIL {text}")
        record["ok"], record["reason"] = False, text
        for path in created:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            except Exception:
                pass
        return False, record, lines

    try:
        import sqlite3

        sqlite_version = sqlite3.sqlite_version
    except Exception:
        sqlite_version = "unavailable"
    record["sqlite_version"] = None if sqlite_version == "unavailable" else sqlite_version
    lines.append(f"MEMORY_STORE_START demonstrations={demonstrations_path} expect={expect} "
                 f"python={sys.version.split()[0]} sqlite={sqlite_version}")

    # 1. The store and its temporary file do not exist; no forbidden input.
    for path in (demonstrations_path, freeze_path, pack_dir):
        if forbidden_path(path):
            return fail("FORBIDDEN_PATH", str(path))
    if store_path.exists() or store_path.is_symlink():
        return fail("STORE_EXISTS")
    if temporary.exists() or temporary.is_symlink():
        return fail("STORE_EXISTS", str(temporary))
    # 2. The imports.
    try:
        import sqlite3  # noqa: F401,F811
        from analytics_agent.learning import SQLiteMemoryStore
    except Exception as exc:
        return fail(f"IMPORT:{type(exc).__name__}")

    # 3. The data file and the pack.
    try:
        data = demonstrations_path.read_bytes()
    except Exception as exc:
        return fail("DATA_UNREADABLE", type(exc).__name__)
    demonstrations_hash = _sha256_bytes(data)
    record["demonstrations_sha256"] = demonstrations_hash
    if demonstrations_sha256 is not None and demonstrations_hash != demonstrations_sha256:
        return fail("DEMONSTRATIONS_SHA256")
    try:
        frozen = _parse_freeze(freeze_path.read_text(encoding="utf-8"))
    except Exception:
        frozen = None
    record["freeze_match"] = frozen == demonstrations_hash
    if not record["freeze_match"]:
        return fail("FREEZE_MISMATCH")
    try:
        collection = loads_strict(data.decode("utf-8"))
    except Exception as exc:
        return fail("DATA_INVALID", type(exc).__name__)
    if not isinstance(collection, dict) or collection.get("schema_version") != DEMO_COLLECTION_SCHEMA:
        return fail("SCHEMA")
    try:
        pack = load_pack(pack_dir)
    except Exception as exc:
        return fail("PACK_UNREADABLE", type(exc).__name__)
    record["context_sha256"] = pack.context_sha256
    if (collection.get("context_ref") != pack.context.context_id
            or collection.get("context_sha256") != pack.context_sha256
            or collection.get("binding_sha256") != pack.binding_sha256):
        return fail("CONTEXT_MISMATCH")
    entries = collection.get("demonstrations")
    if not isinstance(entries, list) or len(entries) != expect:
        return fail("COUNT", str(len(entries) if isinstance(entries, list) else None))
    record["demos"] = len(entries)
    seen: set[str] = set()
    for entry in entries:
        demo_id = entry.get("demo_id") if isinstance(entry, dict) else None
        if not isinstance(demo_id, str) or not DEMO_ID_RE.match(demo_id) or demo_id in seen:
            return fail("DEMO_ID", str(demo_id))
        seen.add(demo_id)

    # 4. Each entry.
    cases: dict[str, GenerationInput] = {}
    for entry in entries:
        demo_id = entry["demo_id"]
        if entry.get("pool") != {"split": "train", "retrieval_eligible": True}:
            return fail("POOL", demo_id)
        try:
            case = GenerationInput.model_validate(entry.get("case"))
        except Exception:
            return fail("CASE_INVALID", demo_id)
        if case.context_ref != pack.context.context_id:
            return fail("CASE_INVALID", demo_id)
        if case.case_id in pack.cases:
            return fail("DEVELOPMENT_CASE", demo_id)
        if case.case_id != demo_id:
            return fail("CASE_ID", demo_id)
        if entry.get("structure") != structure_label(case):
            return fail("STRUCTURE", demo_id)
        codes = leak_findings(entry, pack.dev_cases, context=pack.context)
        if codes:
            return fail("LEAK", f"{demo_id} {','.join(codes)}")
        codes = line_break_findings(entry)
        if codes:
            return fail("CONTROL_CHARACTER", f"{demo_id} {','.join(codes)}")
        steps = entry.get("steps")
        if (not isinstance(steps, list) or not 1 <= len(steps) <= STEP_BUDGET
                or any(not isinstance(s, dict) or s.get("step_index") != i
                       or type(s.get("step_index")) is not int
                       for i, s in enumerate(steps, start=1))):
            return fail("STEPS", demo_id)
        materialized: list[Materialized] = []
        for step in steps:
            index = step["step_index"]
            last = index == len(steps)
            plan = step.get("plan")
            expected_kind = "final" if last else "continue"
            if not isinstance(plan, dict):
                return fail("PLAN_INVALID", f"{demo_id} {index} NOT_AN_OBJECT")
            validation = validate_step(plan, case, step_context(pack.context, materialized),
                                       step_index=index)
            if not validation.valid or validation.kind != expected_kind \
                    or step.get("kind") != expected_kind:
                codes = validation.issue_codes() or [f"KIND_{validation.kind}"]
                return fail("PLAN_INVALID", f"{demo_id} {index} {','.join(codes)}")
            declared = step.get("materialized")
            if last:
                if declared is not None:
                    return fail("MATERIALIZED_MISMATCH", f"{demo_id} {index}")
            else:
                relation = validation.materialized
                try:
                    columns = [(c["name"], c["type"], c["nullable"]) for c in declared["columns"]]
                    rows = declared["rows"]
                    table = declared["table"]
                except Exception:
                    return fail("MATERIALIZED_MISMATCH", f"{demo_id} {index}")
                if (relation is None or table != relation.table
                        or columns != [(c.name, c.type, c.nullable) for c in relation.columns]
                        or type(rows) is not int or not 1 <= rows <= ROW_CAP):
                    return fail("MATERIALIZED_MISMATCH", f"{demo_id} {index}")
                materialized.append(relation)
            if step.get("plan_sha256") != plan_sha256(plan):
                return fail("PLAN_SHA", f"{demo_id} {index}")
        verification = entry.get("verification")
        if (not isinstance(verification, dict) or verification.get("verified") is not True
                or verification.get("leak_check") != "ok"
                or not _aware_iso(verification.get("checked_at"))):
            return fail("NOT_VERIFIED", demo_id)
        cases[demo_id] = case

    # 5. The episodes, appended to the temporary store.
    try:
        episodes = [demonstration_episode(
            entry, cases[entry["demo_id"]], context_id=pack.context.context_id,
            context_hash=pack.context_sha256, binding_hash=pack.binding_sha256,
            demonstrations_hash=demonstrations_hash) for entry in entries]
    except Exception as exc:
        return fail("EPISODE_INVALID", type(exc).__name__)
    created.append(temporary)
    try:
        store = SQLiteMemoryStore(str(temporary))
        try:
            for episode in episodes:
                store.append_episode(episode)
        finally:
            store.close()
    except Exception as exc:
        return fail("STORE_WRITE", type(exc).__name__)

    # 5b. With a ranker: one call for the self-retrieval check and the table of
    # development requests together.  Two calls of 60 seconds would meet the
    # timeout 120 around build-pool, and a failure would read as a timeout
    # instead of a ranking reason.  The one call is a scope's ranking, so the
    # demonstrations and the development cases must share that privacy scope;
    # otherwise the build refuses instead of recording an example that the
    # adapter's own per-scope retrieval could never choose.
    if ranker is not None:
        scopes = sorted({privacy_scope(cases[entry["demo_id"]]) for entry in entries}
                        | {privacy_scope(case) for case in pack.dev_cases})
        if len(scopes) != 1:
            return fail("RANKER_SCOPE", ",".join(scopes))
        try:
            eligible = eligible_episodes(temporary, context=pack.context, scope=scopes[0])
        except Exception as exc:
            return fail("RANKER_EPISODES", type(exc).__name__)
        episodes_by_id = {episode.episode_id: episode for episode in eligible}
        items = [(episode.episode_id, episode.retrieval_text) for episode in eligible]
        queries = ([(entry["demo_id"], cases[entry["demo_id"]].request) for entry in entries]
                   + [(case.case_id, case.request) for case in pack.dev_cases])
        answer, reason, seconds = run_ranker(ranker, items, queries,
                                             number=len(ranker_calls) + 1)
        ranker_calls.append({
            "scope": scopes[0],
            "status": "ok" if answer is not None else "failed",
            "reason": reason,
            "seconds": seconds,
            "items": len(items),
            "queries": len(queries),
            "backend": None if answer is None else dict(answer.backend),
        })
        record["ranker"] = ranker_record(ranker, ranker_calls)
        if answer is None:
            return fail(f"RANKER_FAILED:{reason}")
        for query_id, ranking in answer.rankings.items():
            ranked[query_id] = tuple((episodes_by_id[item_id], score, detail)
                                     for item_id, score, detail in ranking)

    # 6. Self-retrieval through the store and the chain filter.
    pack_case_ids = frozenset(pack.cases)
    pack_requests = [case.request for case in pack.cases.values()]
    demos: dict[str, Demonstration] = {}
    try:
        store = SQLiteMemoryStore(str(temporary))
    except Exception as exc:
        return fail("STORE_REOPEN", type(exc).__name__)
    try:
        for entry in entries:
            demo_id = entry["demo_id"]
            try:
                choice = _choose(store, demo_id, cases[demo_id], context=pack.context,
                                 pack_case_ids=pack_case_ids, pack_requests=pack_requests,
                                 context_hash=pack.context_sha256,
                                 filter_query_text=_SELF_QUERY_SENTINEL,
                                 ranked=None if ranker is None else ranked[demo_id])
            except Exception as exc:
                return fail("SELF_RETRIEVAL", f"{demo_id} {type(exc).__name__}")
            if (choice.status != "chosen" or choice.demonstration is None
                    or choice.demonstration.demo_id != demo_id or not choice.ranking
                    or choice.ranking[0][0] != demo_id):
                return fail("SELF_RETRIEVAL", f"{demo_id} {choice.reason}")
            record["self_retrieval"][demo_id] = 1
            demos[demo_id] = choice.demonstration
            lines.append(f"MEMORY_STORE_SELF {demo_id} rank=1 score={choice.score:.3f}")
    finally:
        store.close()

    # 7. Every block for k = 1..STEP_BUDGET, from the episode as read back.
    for entry in entries:
        demo_id = entry["demo_id"]
        demo = demos[demo_id]
        blocks: dict[str, Any] = {}
        for k in range(1, STEP_BUDGET + 1):
            try:
                text, shown = render_block(demo, k)
            except Exception as exc:
                return fail("RENDER_FAILED", f"{demo_id} {k} {type(exc).__name__}")
            size = added_bytes(text)
            if size > MEMORY_BLOCK_MAX_BYTES:
                return fail("OVER_LIMIT", f"{demo_id} {k} {size}")
            blocks[str(k)] = {"shown_step": shown, "block_bytes": len(text.encode("utf-8")),
                              "added_bytes": size, "block_sha256": _sha256_text(text)}
        record["blocks"][demo_id] = blocks
        lines.append(
            f"MEMORY_STORE_DEMO {demo_id} steps={len(demo.steps)} structure={entry['structure']} "
            f"request_bytes={len(demo.request.encode('utf-8'))} "
            f"added_bytes={'/'.join(str(blocks[str(k)]['added_bytes']) for k in range(1, 4))} "
            f"block_sha256={'/'.join(blocks[str(k)]['block_sha256'] for k in range(1, 4))}")

    # 8. The counts.
    try:
        store = SQLiteMemoryStore(str(temporary))
        try:
            scopes = sorted({privacy_scope(case) for case in cases.values()})
            in_scope = sum(store.count_episodes(
                tenant_id=MEMORY_TENANT, privacy_scope=scope,
                catalog_version=catalog_version(pack.context)) for scope in scopes)
        finally:
            store.close()
        train = store_payloads(temporary, "split = 'train'")
        eligible = len(store_payloads(temporary, "split = 'train' AND retrieval_eligible = 1"))
        dev_eligible = sum(1 for _, payload in train
                           if (json.loads(payload).get("attributes") or {}).get("kind") != DEMO_KIND)
        record["episode_ids"] = [episode_id for episode_id, _ in store_payloads(temporary)]
        record["eligible"], record["dev_eligible"] = eligible, dev_eligible
        content = episodes_sha256(temporary)
    except Exception as exc:
        return fail("STORE_COUNT", type(exc).__name__)
    if in_scope != expect or eligible != expect or len(record["episode_ids"]) != expect:
        return fail("COUNT_IN_SCOPE", str(in_scope))
    if dev_eligible != 0:
        return fail("DEV_ELIGIBLE", str(dev_eligible))
    record["episodes_sha256"] = record["content_sha256"] = content

    # 9. The rename.
    try:
        os.replace(temporary, store_path)
        created.remove(temporary)
        created.append(store_path)
        os.chmod(store_path, 0o600)
        record["store_sha256"] = _sha256_file(store_path)
    except Exception as exc:
        return fail("STORE_RENAME", type(exc).__name__)

    # 10. Every development request, through the adapter's own path.  With a
    # ranker the table reads the answer of 5b's one call; the store is not
    # queried a second time.
    if ranker is None:
        start = open_and_choose(
            store_path, context=pack.context, pack_cases=pack.cases, pack_dir=pack_dir,
            cases_by_trajectory={case.case_id: case for case in pack.dev_cases},
            same_structure=same_structure)
        if start.store_status != "read":
            return fail("DEV_QUERY", f"store {start.store_reason}")
        dev_choices = start.choices
    else:
        dev_choices = {}
        for case in pack.dev_cases:
            try:
                dev_choices[case.case_id] = _choose(
                    None, case.case_id, case, context=pack.context,
                    pack_case_ids=pack_case_ids, pack_requests=pack_requests,
                    context_hash=pack.context_sha256,
                    filter_query_text=case.request, ranked=ranked[case.case_id],
                    structure=structure_label(case) if same_structure else None)
            except Exception as exc:
                return fail("DEV_QUERY", f"{case.case_id} {type(exc).__name__}")
    demo_ids = set(record["episode_ids"])
    for case_id, choice in dev_choices.items():
        named = [entry[0] for entry in choice.ranking] + [entry[0] for entry in choice.filtered]
        if any(episode_id not in demo_ids for episode_id in named):
            return fail("DEV_QUERY", case_id)
        if (choice.status != "chosen"
                and choice.reason not in ("NO_MATCH", "NO_DEMONSTRATION", "NO_SAME_STRUCTURE")):
            return fail("DEV_QUERY", f"{case_id} {choice.reason}")
        record["dev_queries"][case_id] = {
            "chosen": choice.demonstration.demo_id if choice.demonstration else None,
            "matched": choice.matched, "union": choice.union, "score": choice.score,
            "ranking": choice.record()["ranking"],
        }
        lines.append(f"MEMORY_STORE_DEV {case_id} "
                     f"chosen={choice.demonstration.demo_id if choice.demonstration else 'none'} "
                     f"matched={choice.matched} union={choice.union}")
    record["ok"] = True
    lines.append(f"MEMORY_STORE_OK episodes={len(record['episode_ids'])} eligible={eligible} "
                 f"dev_eligible={dev_eligible} episodes_sha256={content} store={store_path}")
    return True, record, lines


# -- the expected choices (Part B) ----------------------------------------------------

class _ExpectedError(Exception):
    """A reason word for MEMORY_EXPECTED_FAIL."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _expected_choices(expected_path: Path | str) -> dict[str, str | None]:
    """The choices of a chain10-expected/v1 file; raises _ExpectedError."""

    try:
        data = loads_strict(Path(expected_path).read_text(encoding="utf-8"))
    except Exception:
        raise _ExpectedError("RECORD") from None
    if not isinstance(data, dict) or data.get("version") != EXPECTED_VERSION:
        raise _ExpectedError("VERSION")
    choices = data.get("choices")
    if not isinstance(choices, dict):
        raise _ExpectedError("CASES")
    for key, value in choices.items():
        if not isinstance(key, str) or not (value is None or isinstance(value, str)):
            raise _ExpectedError("CASES")
    return dict(choices)


def _expected_fail(reason: str) -> tuple[bool, str]:
    return False, f"MEMORY_EXPECTED_FAIL {reason}"


def check_expected_record(record_path: Path | str, expected_path: Path | str,
                          pack_dir: Path | str) -> tuple[bool, str]:
    """Part B, after the build: the pool record's dev_queries against the
    expected choices; (ok, the MEMORY_EXPECTED_OK/FAIL line)."""

    try:
        choices = _expected_choices(expected_path)
    except _ExpectedError as exc:
        return _expected_fail(exc.reason)
    try:
        raw = loads_strict((Path(pack_dir) / "cases.json").read_text(encoding="utf-8"))
        cases = {item["case_id"] for item in raw["cases"]}
    except Exception:
        return _expected_fail("CASES")
    if set(choices) != cases:
        return _expected_fail("CASES")
    try:
        record = loads_strict(Path(record_path).read_text(encoding="utf-8"))
    except Exception:
        return _expected_fail("RECORD")
    if (not isinstance(record, dict) or record.get("version") != POOL_RECORD_VERSION
            or record.get("ok") is not True):
        return _expected_fail("RECORD")
    dev_queries = record.get("dev_queries")
    if not isinstance(dev_queries, dict):
        return _expected_fail("RECORD")
    with_example = 0
    for case_id in sorted(cases):
        entry = dev_queries.get(case_id)
        if not isinstance(entry, Mapping):
            return _expected_fail(f"DIFFERENT {case_id}")
        chosen = entry.get("chosen")
        if chosen != choices[case_id]:
            return _expected_fail(f"DIFFERENT {case_id}")
        if choices[case_id] is not None:
            with_example += 1
    return True, f"MEMORY_EXPECTED_OK cases={len(cases)} with_example={with_example}"


def check_expected_start(memory_path: Path | str, plan_path: Path | str,
                         expected_path: Path | str) -> tuple[bool, str]:
    """Part B, after the model adapter started: every model trajectory of the
    plan has its case's expected example (or none), the store was read, its
    sha256 is unchanged and the same-structure switch was on."""

    try:
        by_case = _expected_choices(expected_path)
    except _ExpectedError as exc:
        return _expected_fail(exc.reason)
    try:
        plan = loads_strict(Path(plan_path).read_text(encoding="utf-8"))
    except Exception:
        return _expected_fail("RECORD")
    trajectories = plan.get("trajectories") if isinstance(plan, dict) else None
    if not isinstance(trajectories, list):
        return _expected_fail("RECORD")
    if any(not isinstance(item, dict) for item in trajectories):
        return _expected_fail("RECORD")
    model = [item for item in trajectories if item.get("mode") == "model"]
    try:
        memory = loads_strict(Path(memory_path).read_text(encoding="utf-8"))
    except Exception:
        return _expected_fail("RECORD")
    if not isinstance(memory, dict):
        return _expected_fail("RECORD")
    if memory.get("version") != MEMORY_VERSION:
        return _expected_fail("VERSION")
    choices = memory.get("choices")
    if not isinstance(choices, dict):
        return _expected_fail("RECORD")
    with_example = 0
    for item in model:
        tid, case_id = item.get("id"), item.get("case_id")
        if not isinstance(tid, str) or not isinstance(case_id, str):
            return _expected_fail("RECORD")
        if case_id not in by_case:
            return _expected_fail("CASES")
        expected = by_case[case_id]
        choice = choices.get(tid)
        if not isinstance(choice, Mapping):
            return _expected_fail(f"DIFFERENT {tid}")
        chosen = choice.get("episode_id") if choice.get("status") == "chosen" else None
        if chosen != expected:
            return _expected_fail(f"DIFFERENT {tid}")
        if expected is not None:
            with_example += 1
    if memory.get("store_status") != "read":
        return _expected_fail("STORE status")
    if (memory.get("store_sha256_before") is None
            or memory.get("store_sha256_before") != memory.get("store_sha256_after")):
        return _expected_fail("STORE sha256")
    if memory.get("same_structure") is not True:
        return _expected_fail("SAME_STRUCTURE")
    return True, f"MEMORY_EXPECTED_OK trajectories={len(model)} with_example={with_example}"



# -- the archive ---------------------------------------------------------------------

# Reasons of the archive's record that make chain-memory.py exit 2.
ARCHIVE_STORE_REASONS = ("BAD_ARGUMENT", "PACK_UNREADABLE", "PLAN_UNREADABLE",
                         "IMPORT", "POOL_STORE", "STORE_OPEN_FAILED", "FORBIDDEN_PATH")


class _Skip(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _read_json_file(path: Path, label: str) -> Any:
    try:
        return loads_strict(path.read_text(encoding="utf-8"))
    except Exception:
        raise _Skip(f"unreadable {label}") from None


def run_episode(
    *,
    run_label: str,
    arm: str,
    trajectory_id: str,
    case: GenerationInput,
    context: ContextPackage,
    trajectory: Mapping[str, Any],
    calls: Sequence[tuple[str, Mapping[str, Any], str]],
    trajectory_sha256: str,
    summary: Mapping[str, Any] | None,
    created_at: str,
) -> Any:
    """One trajectory of a run as a dev, non-retrievable LearningEpisode.
    ``calls`` holds (file name, record, sha256 of the file) in call order."""

    from analytics_agent.learning import LearningEpisode

    step_records = [call["step"] for _, call, _ in calls if isinstance(call.get("step"), Mapping)]
    step_records.sort(key=lambda step: step["step_index"])
    observed = {entry.get("step_index"): entry for entry in trajectory.get("steps") or []
                if isinstance(entry, Mapping)}
    error_types: list[str] = []
    steps = []
    for step in step_records:
        attempts = [a for a in step.get("attempts") or [] if isinstance(a, Mapping)]
        for attempt in attempts:
            for code in list(attempt.get("issue_codes") or []) + [attempt.get("refusal_code")]:
                if isinstance(code, str) and code.strip() and code not in error_types:
                    error_types.append(code)
        emitted = step.get("outcome") == "emitted"
        refusal = None
        if not emitted:
            last = attempts[-1] if attempts else {}
            detail = list(last.get("issue_codes") or [])
            if not detail and last.get("refusal_code"):
                detail = [last["refusal_code"]]
            if not detail and isinstance(last.get("model"), Mapping) and last["model"].get("error_code"):
                detail = [last["model"]["error_code"]]
            refusal = {"verdict": last.get("verdict", step.get("outcome")), "detail_codes": detail}
        seen = observed.get(step["step_index"]) or {}
        steps.append({
            "step_index": step["step_index"],
            "kind": step.get("kind"),
            "outcome": step.get("outcome"),
            "rewrite_stop": step.get("rewrite_stop"),
            "op_ids": list(step.get("op_ids") or []),
            "prompt_sha256": step.get("prompt_sha256"),
            "observed": seen.get("observed"),
            "observed_rows": seen.get("observed_rows"),
            "attempts": len(attempts),
            "verdicts": [a.get("verdict") for a in attempts],
            "issue_codes": [list(a.get("issue_codes") or []) for a in attempts],
            "accepted_plan": step.get("candidate") if emitted else None,
            "refusal": refusal,
            "memory": step.get("memory"),
        })
    last_kind = steps[-1]["kind"] if steps else None
    disposition = last_kind if last_kind in ("clarify", "reject") else "generate"
    attributes = {
        "kind": RUN_EPISODE_KIND,
        "attributes_version": RUN_EPISODE_ATTRIBUTES_VERSION,
        "release": "chain9",
        "run_label": run_label,
        "arm": arm,
        "trajectory_id": trajectory_id,
        "case_id": case.case_id,
        **{key: trajectory.get(key) for key in (
            "seed", "rewrite_seed", "max_rewrites", "prompt_version", "repair_version",
            "compiler_version", "planner_calls", "adapter_stop_reason", "adapter_stop_detail")},
        "reached_final_step": trajectory.get("adapter_stop_reason") == "final",
        "memory": trajectory.get("memory") if arm == "on" else None,
        "summary": None if summary is None else {
            key: summary.get(key) for key in ("outcome", "parent_status", "failed_child")},
        "steps": steps,
        "records": {
            "trajectory_json_sha256": trajectory_sha256,
            "calls": [{"name": name, "sha256": sha} for name, _, sha in calls],
        },
    }
    return LearningEpisode(
        episode_id=f"chain9/{run_label}/{arm}/{trajectory_id}",
        tenant_id=MEMORY_TENANT,
        privacy_scope=privacy_scope(case),
        catalog_version=catalog_version(context),
        split="dev",
        disposition=disposition,
        retrieval_eligible=False,
        request_text=case.request,
        request_hash=_sha256_text(case.request),
        error_types=tuple(error_types),
        outcome_ref=f"adapter/{trajectory_id}/trajectory.json",
        created_at=created_at,
        attributes=json.loads(json.dumps(attributes)),
    )


def _trajectory_records(directory: Path, trajectory_id: str, case_id: str,
                        case: GenerationInput | None):
    """The checked records of one trajectory; _Skip with the reason otherwise."""

    if not directory.is_dir():
        raise _Skip("not_started")
    trajectory_path = directory / "trajectory.json"
    trajectory = _read_json_file(trajectory_path, "trajectory.json")
    if not isinstance(trajectory, dict):
        raise _Skip("unreadable trajectory.json")
    try:
        trajectory_sha = _sha256_file(trajectory_path)
    except Exception:
        raise _Skip("unreadable trajectory.json") from None
    names = sorted(p.name for p in directory.iterdir() if _CALL_RE.match(p.name))
    calls = []
    for name in names:
        call = _read_json_file(directory / name, name)
        if not isinstance(call, dict):
            raise _Skip(f"unreadable {name}")
        calls.append((name, call, _sha256_file(directory / name)))
    if trajectory.get("trajectory_id") != trajectory_id or any(
            call.get("trajectory_id") != trajectory_id for _, call, _ in calls):
        raise _Skip("trajectory_id_mismatch")
    if case is None or trajectory.get("case_id") != case_id or any(
            call.get("case_id") != case_id for _, call, _ in calls):
        raise _Skip("case_mismatch")
    numbers = [int(_CALL_RE.match(name).group(1)) for name, _, _ in calls]
    if numbers != list(range(1, len(calls) + 1)) or any(
            call.get("call") != number for number, (_, call, _) in zip(numbers, calls)):
        raise _Skip("call_gap")
    if trajectory.get("planner_calls") != len(calls):
        raise _Skip("call_count")
    indices = [call["step"].get("step_index") for _, call, _ in calls
               if isinstance(call.get("step"), Mapping)]
    if len(indices) != len(set(indices)) or any(type(i) is not int for i in indices):
        raise _Skip("duplicate_step")
    ending = "\nrequest: " + case.request + "\n}"
    for _, call, _ in calls:
        step = call.get("step")
        if not isinstance(step, Mapping):
            continue
        try:
            content = step["prompt"][1]["content"]
        except Exception:
            raise _Skip("request_mismatch") from None
        if not isinstance(content, str) or not content.endswith(ending):
            raise _Skip("request_mismatch")
    return trajectory, trajectory_sha, calls


def write_run_episodes(
    run_dir: Path | str,
    arm: str,
    pack_dir: Path | str,
    store_path: Path | str,
    export_path: Path | str,
    run_label: str,
    summary_path: Path | str | None = None,
    created_at: str | None = None,
) -> tuple[bool, dict[str, Any], list[str]]:
    """The archive: one episode per trajectory of <run_dir>/plan-model.json, from
    <run_dir>/adapter/<id>/, into an episodes store that holds no train episode.

    Returns (ok, record, marker lines).  ``ok`` is true exactly when no stored
    episode differs from the one built and every skipped trajectory was
    ``not_started``.  A record whose ``reason`` is set (one of
    ``ARCHIVE_STORE_REASONS``) means nothing was archived."""

    run_dir, pack_dir = Path(run_dir), Path(pack_dir)
    store_path, export_path = Path(store_path), Path(export_path)
    lines: list[str] = []
    record: dict[str, Any] = {
        "version": ARCHIVE_RECORD_VERSION, "ok": False, "reason": None, "arm": arm,
        "planned": 0, "written": 0, "same": 0, "different": 0, "skipped": {},
        "store_episodes": None, "episodes_sha256": None, "store_sha256": None,
    }

    def stop(reason: str) -> tuple[bool, dict[str, Any], list[str]]:
        record["reason"] = reason
        lines.append(f"MEMORY_EPISODES_FAILED arm={arm} {reason}")
        return False, record, lines

    if arm not in MEMORY_MODES:
        return stop("BAD_ARGUMENT arm")
    if not isinstance(run_label, str) or not RUN_LABEL_RE.match(run_label):
        return stop("BAD_ARGUMENT run_label")
    if created_at is not None and not _aware_iso(created_at):
        return stop("BAD_ARGUMENT created_at")
    for path in (run_dir, pack_dir, store_path, export_path, summary_path):
        if path is not None and forbidden_path(path):
            return stop(f"FORBIDDEN_PATH {path}")
    try:
        pack = load_pack(pack_dir)
    except Exception as exc:
        return stop(f"PACK_UNREADABLE {type(exc).__name__}")
    try:
        specs = loads_strict((run_dir / "plan-model.json").read_text(encoding="utf-8"))["trajectories"]
        if not isinstance(specs, list) or any(
                not isinstance(s, dict) or not isinstance(s.get("id"), str) for s in specs):
            raise ValueError("trajectories")
    except Exception as exc:
        return stop(f"PLAN_UNREADABLE {type(exc).__name__}")
    # The summary is optional (the job archives before chain-summary.py runs):
    # a missing or unreadable file gives summary null in every episode.
    summaries: dict[str, Any] | None = None
    record["summary"] = "not_given"
    if summary_path is not None:
        if not Path(summary_path).is_file():
            record["summary"] = "missing"
        else:
            try:
                views = loads_strict(Path(summary_path).read_text(encoding="utf-8"))["trajectories"]
                summaries = {view["trajectory_id"]: view for view in views
                             if isinstance(view, dict)}
                record["summary"] = "read"
            except Exception as exc:
                record["summary"] = f"unreadable {type(exc).__name__}"
    try:
        from analytics_agent.learning import DuplicateEpisodeError, SQLiteMemoryStore
    except Exception as exc:
        return stop(f"IMPORT:{type(exc).__name__}")
    if store_path.exists():
        try:
            train = len(store_payloads(store_path, "split = 'train'"))
        except Exception as exc:
            return stop(f"STORE_OPEN_FAILED:{type(exc).__name__}")
        if train:
            return stop("POOL_STORE")
    try:
        store = SQLiteMemoryStore(str(store_path))
    except Exception as exc:
        return stop(f"STORE_OPEN_FAILED:{type(exc).__name__}")

    try:
        for spec in specs:
            trajectory_id = spec["id"]
            case_id = spec.get("case_id")
            case = pack.cases.get(case_id) if isinstance(case_id, str) else None
            record["planned"] += 1
            try:
                trajectory, trajectory_sha, calls = _trajectory_records(
                    run_dir / "adapter" / trajectory_id, trajectory_id, str(case_id), case)
                if created_at is not None:
                    stamp = created_at
                else:
                    try:
                        stamp = datetime.strptime(
                            calls[-1][1]["received_at"], STAMP_FORMAT).isoformat()
                    except Exception:
                        raise _Skip("bad_timestamp") from None
                try:
                    episode = run_episode(
                        run_label=run_label, arm=arm, trajectory_id=trajectory_id, case=case,
                        context=pack.context, trajectory=trajectory, calls=calls,
                        trajectory_sha256=trajectory_sha,
                        summary=None if summaries is None else summaries.get(trajectory_id),
                        created_at=stamp)
                except Exception as exc:
                    raise _Skip(f"malformed {type(exc).__name__}") from None
            except _Skip as skip:
                record["skipped"][trajectory_id] = skip.reason
                lines.append(f"MEMORY_EPISODE_SKIPPED {trajectory_id} {skip.reason}")
                continue
            except Exception as exc:  # a record of an unexpected shape
                reason = f"malformed {type(exc).__name__}"
                record["skipped"][trajectory_id] = reason
                lines.append(f"MEMORY_EPISODE_SKIPPED {trajectory_id} {reason}")
                continue
            try:
                store.append_episode(episode)
            except DuplicateEpisodeError:
                stored = store.get_episode(
                    episode.episode_id, tenant_id=episode.tenant_id,
                    privacy_scope=episode.privacy_scope, catalog_version=episode.catalog_version)
                built = json.loads(json.dumps(episode.to_dict(), sort_keys=True))
                if stored is not None and json.loads(
                        json.dumps(stored.to_dict(), sort_keys=True)) == built:
                    record["same"] += 1
                    lines.append(f"MEMORY_EPISODE_SAME {trajectory_id} {episode.episode_id}")
                else:
                    record["different"] += 1
                    lines.append(f"MEMORY_EPISODE_DIFFERENT {trajectory_id} {episode.episode_id}")
                continue
            except Exception as exc:
                record["skipped"][trajectory_id] = f"store_refused {type(exc).__name__}"
                lines.append(f"MEMORY_EPISODE_SKIPPED {trajectory_id} store_refused "
                             f"{type(exc).__name__}")
                continue
            record["written"] += 1
            steps = sum(1 for _, call, _ in calls if isinstance(call.get("step"), Mapping))
            lines.append(f"MEMORY_EPISODE_WRITTEN {trajectory_id} {episode.episode_id} "
                         f"steps={steps} stop={trajectory.get('adapter_stop_reason')}")
    finally:
        store.close()

    payloads = store_payloads(store_path)
    _write_lines(export_path, [json.dumps(json.loads(payload), sort_keys=True,
                                          ensure_ascii=False) for _, payload in payloads])
    record["store_episodes"] = len(payloads)
    record["episodes_sha256"] = episodes_sha256(store_path)
    record["store_sha256"] = _sha256_file(store_path)
    record["ok"] = record["different"] == 0 and all(
        reason == "not_started" for reason in record["skipped"].values())
    lines.append(
        f"MEMORY_EPISODES_DONE arm={arm} planned={record['planned']} written={record['written']} "
        f"same={record['same']} different={record['different']} "
        f"skipped={len(record['skipped'])} store_episodes={record['store_episodes']} "
        f"episodes_sha256={record['episodes_sha256']}")
    return record["ok"], record, lines


__all__ = [
    "BLOCK_KEY",
    "BLOCK_OVERHEAD_BYTES",
    "BLOCK_PURPOSE",
    "DEMO_ATTRIBUTES_VERSION",
    "DEMO_COLLECTION_SCHEMA",
    "DEMO_ID_RE",
    "DEMO_KIND",
    "EXEMPT_INTEGERS",
    "EXEMPT_LABELS",
    "MEMORY_BLOCK_MAX_BYTES",
    "MEMORY_MODES",
    "MEMORY_RETRIEVE_LIMIT",
    "MEMORY_TENANT",
    "MEMORY_VERSION",
    "RANKING_KEPT",
    "RUN_EPISODE_ATTRIBUTES_VERSION",
    "RUN_EPISODE_KIND",
    "RUN_LABEL_RE",
    "DemoStep",
    "Demonstration",
    "MemoryChoice",
    "MemoryStart",
    "added_bytes",
    "block_for_step",
    "build_store",
    "catalog_version",
    "context_sha256",
    "demonstration_episode",
    "demonstration_from_episode",
    "development_column_names",
    "episodes_sha256",
    "leak_findings",
    "line_break_findings",
    "load_pack",
    "open_and_choose",
    "privacy_scope",
    "render_block",
    "run_episode",
    "structure_label",
    "write_memory_start",
    "write_run_episodes",
]
