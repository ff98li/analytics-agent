"""Release chain10: the write-back from a donor run's records to a frozen pool pack.

The gate and the collection live here; ``deploy/soc/stack/chain-writeback.py`` is
the thin command line over :func:`execute` (this module prints nothing).

One donor run (the eight training requests, without memory) is read from its
collected evidence: ``run-plan.json``, ``adapter/<trajectory>/`` (call files and
``trajectory.json``) and ``trajectories/<trajectory>/child-<k>-result.json``.
Every model trajectory goes through the gate of the release page, in its order
(NOT_FINAL, RECORD/VERDICT_MISMATCH, TABLES/ROLES, PLAN, PREDICATES, LEAK,
BLOCK).  Per donor the passing trajectory with the lower seed becomes one
demonstration; the collection is written as ``pool-pack/`` and checked once by
``memory.build_store(..., same_structure=True)`` on the test pack.

Broken inputs (an unreadable plan, verdicts or predicates file, a pack
mismatch, an unknown case, an existing output directory) raise InputError; a
damaged trajectory record is a gate refusal (RECORD), not an input error.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from analytics_agent.chain import memory
from analytics_agent.chain.step import step_context, validate_step
from analytics_agent.dynamic.models import GenerationInput
from analytics_agent.chain.memory import (
    DEMO_COLLECTION_SCHEMA,
    MEMORY_BLOCK_MAX_BYTES,
    Demonstration,
    DemoStep,
)

VERSION = "chain10-writeback/v1"
METHOD = "chain10-writeback/v1"
VERDICTS_VERSION = "chain10-compare/v1"
RUN_LABEL_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
CALL_RE = re.compile(r"^call-(\d{3})\.json$")
LEAF_RE = re.compile(r"^leaf_retrieval_round_(\d+)_(.+)_\d+$")
LISTED_OPS = ("ge", "lt", "in")
ALLOWED_PREDICATE_OPS = ("ge", "lt", "in")


class InputError(Exception):
    """A broken input: the command line exits 2."""


class Refusal(Exception):
    """A gate refusal of one trajectory."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# -- small helpers -------------------------------------------------------------------

def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path | str) -> str:
    return _sha256(Path(path).read_bytes())


def _read_json(path: Path | str, what: str) -> Any:
    try:
        return memory.loads_strict(Path(path).read_text(encoding="utf-8"))
    except Exception:
        raise InputError(f"{what} unreadable") from None


def _read_bytes(path: Path | str, what: str) -> bytes:
    try:
        return Path(path).read_bytes()
    except Exception:
        raise InputError(f"{what} unreadable") from None


def _write_json(path: Path, value: Any, *, sort_keys: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with open(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600),
              "w", encoding="utf-8") as handle:
        json.dump(value, handle, indent=2, sort_keys=sort_keys, ensure_ascii=False)
        handle.write("\n")
    os.replace(temporary, path)


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with open(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600),
              "w", encoding="utf-8") as handle:
        handle.write(text)
    os.replace(temporary, path)


def _aware_iso(text: Any) -> bool:
    if not isinstance(text, str):
        return False
    try:
        return datetime.datetime.fromisoformat(text).tzinfo is not None
    except ValueError:
        return False


def _checked_at(value: str | None) -> str:
    if value is None:
        return datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    if not _aware_iso(value):
        raise InputError("--checked-at is not an aware ISO time")
    return value


def _df_rows(item: Mapping[str, Any]) -> int:
    """The number of rows a child result's table holds.

    The driver writes pandas' ``to_json()``: a string of column-major columns
    (older records may hold the decoded object)."""

    try:
        df = item["table"]["df"]
    except Exception:
        return -1
    if isinstance(df, str):
        try:
            df = json.loads(df)
        except Exception:
            return -1
    if not isinstance(df, Mapping):
        return -1
    lengths = [len(value) for value in df.values() if isinstance(value, Mapping)]
    return max(lengths) if lengths else 0


def _same_json(a: Any, b: Any) -> bool:
    """JSON value equality: true is not 1, numbers compare by value."""

    if isinstance(a, bool) or isinstance(b, bool):
        return a is b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    if type(a) is not type(b):
        return False
    return a == b


def _instant(value: Any) -> Any:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.astimezone(datetime.timezone.utc)


def _same_literal(a: Any, b: Any, column_type: str | None) -> bool:
    """A timestamp literal compares as an instant; any other as the same JSON value."""

    if column_type == "timestamp":
        instant_a, instant_b = _instant(a), _instant(b)
        if instant_a is not None and instant_b is not None:
            return instant_a == instant_b
    return _same_json(a, b)


def _unique_values(values: Sequence[Any], column_type: str | None) -> list[Any]:
    unique: list[Any] = []
    for value in values:
        if not any(_same_literal(value, kept, column_type) for kept in unique):
            unique.append(value)
    return unique


def _same_value_set(left: Sequence[Any], right: Sequence[Any], column_type: str | None) -> bool:
    """An IN list compares as a set (duplicates and order are no difference)."""

    unique_left = _unique_values(left, column_type)
    unique_right = _unique_values(right, column_type)
    if len(unique_left) != len(unique_right):
        return False
    return all(any(_same_literal(value, candidate, column_type) for candidate in unique_right)
               for value in unique_left)


# -- the inputs ----------------------------------------------------------------------

@dataclass(frozen=True)
class Packs:
    context: Any
    context_sha256: str
    binding_sha256: str
    train: Any
    test: Any
    train_cases: Mapping[str, GenerationInput]
    train_dir: Path
    test_dir: Path


def load_packs(train_pack: Path | str, test_pack: Path | str) -> Packs:
    try:
        train = memory.load_pack(Path(train_pack))
        test = memory.load_pack(Path(test_pack))
    except Exception:
        raise InputError("pack unreadable") from None
    for name in ("context.json", "physical-binding.json"):
        left = _read_bytes(Path(train_pack) / name, f"train pack {name}")
        right = _read_bytes(Path(test_pack) / name, f"test pack {name}")
        if left != right:
            raise InputError(f"pack mismatch {name}")
    train_cases: dict[str, GenerationInput] = {}
    try:
        raw = memory.loads_strict((Path(train_pack) / "cases.json").read_text(encoding="utf-8"))
        for item in raw["cases"]:
            case = GenerationInput.model_validate(item)
            train_cases[case.case_id] = case
    except Exception:
        raise InputError("train cases unreadable") from None
    if not train_cases:
        raise InputError("train cases empty")
    return Packs(train.context, train.context_sha256, train.binding_sha256,
                 train, test, train_cases, Path(train_pack), Path(test_pack))


def load_plan(run_dir: Path | str) -> dict[str, Any]:
    payload = _read_json(Path(run_dir) / "run-plan.json", "run plan")
    if not isinstance(payload, dict) or not isinstance(payload.get("trajectories"), list):
        raise InputError("run plan has no trajectories")
    return payload


def load_verdicts(path: Path | str) -> tuple[dict[str, Any], str]:
    raw = _read_bytes(path, "verdicts file")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception:
        raise InputError("verdicts unreadable") from None
    if not isinstance(payload, dict) or payload.get("version") != VERDICTS_VERSION \
            or not isinstance(payload.get("trajectories"), dict):
        raise InputError("verdicts have another version")
    return payload, _sha256(raw)


Predicate = tuple[str, str, str, Any]  # table, column, op, value


def load_predicates(path: Path | str, donors: Sequence[str]) -> tuple[dict[str, list[Predicate]], str]:
    raw = _read_bytes(path, "predicates file")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception:
        raise InputError("predicates unreadable") from None
    if not isinstance(payload, dict):
        raise InputError("predicates are not an object")
    if set(payload) != set(donors):
        raise InputError("predicates do not name every donor")
    predicates: dict[str, list[Predicate]] = {}
    for case_id, tables in payload.items():
        if not isinstance(tables, dict):
            raise InputError(f"predicates for {case_id} are not an object")
        listed: list[Predicate] = []
        for table, items in tables.items():
            if not isinstance(table, str) or not isinstance(items, list):
                raise InputError(f"predicates for {case_id} are malformed")
            for item in items:
                if (not isinstance(item, list) or len(item) != 3
                        or not isinstance(item[0], str) or item[1] not in ALLOWED_PREDICATE_OPS):
                    raise InputError(f"predicate in {case_id} is malformed")
                column, op, value = item
                if op == "in" and not isinstance(value, list):
                    raise InputError(f"predicate in {case_id} has no list")
                listed.append((table, column, op, value))
        predicates[case_id] = listed
    return predicates, _sha256(raw)


# -- reading one trajectory ----------------------------------------------------------

@dataclass
class ParsedStep:
    step_index: int
    kind: str
    plan: dict[str, Any]
    plan_sha256: str
    attempts: int
    reply_sha256: str
    observed_rows: int | None
    compiled: list[dict[str, Any]]
    execution: dict[str, Any] = field(default_factory=dict)


@dataclass
class ParsedTrajectory:
    trajectory_id: str
    case_id: str
    seed: int
    mode: str
    stop_reason: str | None
    steps: list[ParsedStep]
    call_files: list[tuple[str, str]]
    materialized: list[memory.Materialized] = field(default_factory=list)
    blocks: list[int] = field(default_factory=list)


def _entry_of(run_dir: Path, trajectory_id: str) -> Path:
    return Path(run_dir) / "adapter" / trajectory_id


def _model_steps_from_adapter(run_dir: Path, trajectory_id: str) -> ParsedTrajectory:
    """Everything of 5.1 that does not need validate_step; raises Refusal."""

    adapter = _entry_of(run_dir, trajectory_id)
    if not adapter.is_dir():
        raise Refusal("RECORD adapter directory missing")
    try:
        summary = memory.loads_strict((adapter / "trajectory.json").read_text(encoding="utf-8"))
    except Exception:
        raise Refusal("RECORD trajectory.json unreadable") from None
    if not isinstance(summary, dict):
        raise Refusal("RECORD trajectory.json is not an object")
    stop = summary.get("adapter_stop_reason")
    case_id, seed = summary.get("case_id"), summary.get("seed")
    if summary.get("trajectory_id") != trajectory_id:
        raise Refusal("RECORD trajectory.json names another trajectory")
    if not isinstance(case_id, str) or type(seed) is not int:
        raise Refusal("RECORD trajectory.json names no case and seed")
    summary_steps = summary.get("steps")
    call_names: list[str] = []
    for name in sorted(os.listdir(adapter)):
        match = CALL_RE.match(name)
        if match:
            call_names.append(name)
    numbers = [int(CALL_RE.match(name).group(1)) for name in call_names]
    if numbers != list(range(1, len(numbers) + 1)):
        raise Refusal("RECORD call files are not numbered without a gap")
    if not call_names:
        raise Refusal("RECORD no call file")
    call_files: list[tuple[str, str]] = []
    calls: list[tuple[str, dict[str, Any]]] = []
    for name in call_names:
        path = adapter / name
        try:
            call = memory.loads_strict(path.read_text(encoding="utf-8"))
        except Exception:
            raise Refusal(f"RECORD {name} unreadable") from None
        if not isinstance(call, dict):
            raise Refusal(f"RECORD {name} is not an object")
        if (call.get("trajectory_id") != trajectory_id or call.get("case_id") != case_id
                or call.get("seed") != seed):
            raise Refusal(f"RECORD {name} names another trajectory")
        call_files.append((name, _sha256_file(path)))
        calls.append((name, call))
    # The driver's request after a final step carries no step; the step-bearing
    # calls are the trajectory's steps 1..n in order (a rewrite stays in one call).
    step_calls = [(name, call["step"]) for name, call in calls if call.get("step") is not None]
    if not step_calls:
        raise Refusal("RECORD no step in the call files")
    trailing = [(name, call) for name, call in calls if call.get("step") is None]
    if any(not isinstance(step, dict) for _name, step in step_calls):
        raise Refusal("RECORD a step is not an object")
    first_stepless = next((index for index, (name, call) in enumerate(calls)
                           if call.get("step") is None), None)
    if first_stepless is not None and any(
            calls[index][1].get("step") is not None
            for index in range(first_stepless, len(calls))):
        raise Refusal("RECORD a step follows a step-less call")
    if len(step_calls) != len(calls) - len(trailing):
        raise Refusal("RECORD the call files do not pair")
    steps: list[ParsedStep] = []
    for name, step in step_calls:
        index = step.get("step_index")
        if type(index) is not int or index != len(steps) + 1:
            raise Refusal(f"RECORD {name} step index {index}")
        if step.get("outcome") != "emitted":
            raise Refusal(f"RECORD step {index} outcome {step.get('outcome')}")
        attempts = step.get("attempts")
        if not isinstance(attempts, list) or not attempts:
            raise Refusal(f"RECORD step {index} has no attempt")
        for attempt in attempts[:-1]:
            if not isinstance(attempt, dict) or attempt.get("verdict") == "accepted":
                raise Refusal(f"RECORD step {index} accepts a non-last attempt")
        last = attempts[-1]
        if not isinstance(last, dict) or last.get("verdict") != "accepted":
            raise Refusal(f"RECORD step {index} last attempt is not accepted")
        candidate = step.get("candidate")
        if not isinstance(candidate, dict) or last.get("candidate") != candidate:
            raise Refusal(f"RECORD step {index} candidate and accepted attempt differ")
        model = last.get("model") if isinstance(last.get("model"), dict) else {}
        raw_text = model.get("raw_text")
        if not isinstance(raw_text, str):
            raise Refusal(f"RECORD step {index} has no model reply")
        try:
            plan = memory.loads_strict(raw_text)
        except Exception:
            raise Refusal(f"RECORD step {index} reply is not strict JSON") from None
        if not isinstance(plan, dict) or plan != candidate:
            raise Refusal(f"RECORD step {index} reply and candidate differ")
        kind = step.get("kind")
        if kind not in ("continue", "final"):
            raise Refusal(f"RECORD step {index} has no kind")
        if index == len(step_calls) and kind != "final":
            raise Refusal(f"RECORD step {index} is not final")
        if index < len(step_calls) and kind != "continue":
            raise Refusal(f"RECORD step {index} is not a continue step")
        observed_rows = step.get("observed_rows")
        if isinstance(summary_steps, list):
            # The cluster's layout: trajectory.json is the record of every step's
            # observation; a call file is written before the next request arrives.
            if len(summary_steps) != len(step_calls) \
                    or any(not isinstance(item, dict) or item.get("step_index") != position
                           for position, item in enumerate(summary_steps, start=1)):
                raise Refusal("RECORD trajectory.json steps do not match the calls")
            summary_step = summary_steps[index - 1]
            if kind == "continue" and summary_step.get("observed") is not True:
                raise Refusal(f"RECORD step {index} was not observed")
            observed_rows = summary_step.get("observed_rows")
        if kind == "continue" and (type(observed_rows) is not int
                                   or not 1 <= observed_rows <= 1000):
            raise Refusal(f"RECORD step {index} observed rows {observed_rows}")
        compiled = step.get("compiled")
        if not isinstance(compiled, list) or not compiled:
            raise Refusal(f"RECORD step {index} compiled nothing")
        for entry in compiled:
            if (not isinstance(entry, dict) or not isinstance(entry.get("op_id"), str)
                    or not entry.get("op_id")
                    or not isinstance(entry.get("node_id"), str) or not entry.get("node_id")):
                raise Refusal(f"RECORD step {index} compiled entry")
        execution = step.get("execution")
        if (not isinstance(execution, dict) or not isinstance(execution.get("roots"), list)
                or any(not isinstance(node, str) for node in execution["roots"])
                or not isinstance(execution.get("not_run"), list)
                or any(not isinstance(node, str) for node in execution["not_run"])):
            raise Refusal(f"RECORD step {index} has no execution roots")
        if kind == "continue":
            if len(compiled) != 1:
                raise Refusal(f"RECORD step {index} compiled {len(compiled)} relations")
            leaf_rows = _child_rows(run_dir, trajectory_id, index, compiled[0]["op_id"])
            if leaf_rows != observed_rows:
                raise Refusal(f"RECORD step {index} observed {observed_rows} rows, "
                              f"child result has {leaf_rows}")
        steps.append(ParsedStep(index, kind, plan, memory.plan_sha256(plan),
                                len(attempts), _sha256(raw_text.encode("utf-8")),
                                observed_rows if type(observed_rows) is int else None,
                                compiled, execution))
    return ParsedTrajectory(trajectory_id, case_id, seed, "model", stop, steps, call_files)


def _child_rows(run_dir: Path, trajectory_id: str, step_index: int, op_id: str) -> int:
    path = Path(run_dir) / "trajectories" / trajectory_id / f"child-{step_index}-result.json"
    try:
        result = memory.loads_strict(path.read_text(encoding="utf-8"))
    except Exception:
        raise Refusal(f"RECORD child-{step_index}-result.json unreadable") from None
    if not isinstance(result, dict) or result.get("ok") is not True:
        raise Refusal(f"RECORD child-{step_index}-result.json is not ok")
    try:
        outputs = result["data"]["result"]["outputs"]
        round_out = outputs[f"round_{step_index}"]
    except Exception:
        raise Refusal(f"RECORD child-{step_index}-result.json has no round") from None
    if not isinstance(round_out, dict):
        raise Refusal(f"RECORD child-{step_index}-result.json round is malformed")
    pattern = re.compile(r"^leaf_retrieval_round_%d_%s_\d+$" % (step_index, re.escape(op_id)))
    keys = sorted(name for name in round_out if pattern.match(name))
    if len(keys) != 1:
        raise Refusal(f"RECORD step {step_index} op {op_id}: {len(keys)} child relations")
    total = 0
    for text in round_out[keys[0]]:
        try:
            item = json.loads(text) if isinstance(text, str) else text
        except Exception:
            raise Refusal(f"RECORD child {step_index} row unreadable") from None
        if not isinstance(item, dict):
            raise Refusal(f"RECORD child {step_index} row malformed")
        total += _df_rows(item)
    return total


# -- the predicates gate -------------------------------------------------------------

@dataclass
class _PlanGraph:
    steps: list[dict[str, Any]]
    nodes: list[dict[str, Mapping[str, Any]]]
    materialized_source: dict[str, tuple[int, str]]  # chain table -> (step index, from_node)
    name_by_node: dict[tuple[int, str], str]  # (step index, from_node) -> chain table


def _graph(plans: Sequence[dict[str, Any]], materialized: Sequence[memory.Materialized]) -> _PlanGraph:
    nodes = [{node["node_id"]: node for node in plan["nodes"]} for plan in plans]
    source_by_table: dict[str, tuple[int, str]] = {}
    name_by_node: dict[tuple[int, str], str] = {}
    for relation in materialized:
        step_index = relation.step_index - 1
        source_by_table[relation.table] = (step_index, relation.from_node)
        name_by_node[(step_index, relation.from_node)] = relation.table
    return _PlanGraph(list(plans), nodes, source_by_table, name_by_node)


def _successors(graph: _PlanGraph, step: int, node_id: str) -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    for candidate_id in graph.nodes[step]:
        node = graph.nodes[step][candidate_id]
        if node_id in (node.get("inputs") or []):
            out.append((step, candidate_id))
    table = graph.name_by_node.get((step, node_id))
    if table is not None:
        for later in range(step + 1, len(graph.nodes)):
            for candidate_id in graph.nodes[later]:
                node = graph.nodes[later][candidate_id]
                if node.get("op") == "scan" \
                        and (node.get("params") or {}).get("table") == table:
                    out.append((later, candidate_id))
    return out


def _paths(graph: _PlanGraph, start: tuple[int, str], targets: set[int]) -> list[list[tuple[int, str]]]:
    """Every path from the start node to an executed relation of the final step."""

    paths: list[list[tuple[int, str]]] = []

    def walk(path: list[tuple[int, str]]) -> None:
        step, node_id = path[-1]
        if step == len(graph.nodes) - 1 and node_id in targets:
            paths.append(list(path))
            return
        for nxt in _successors(graph, step, node_id):
            if nxt in path:
                raise Refusal("PREDICATES cycle in the chain")
            walk(path + [nxt])
            if len(paths) > 500:
                raise Refusal("PREDICATES too many paths")
        return

    walk([start])
    return paths


def _listed_columns_for(predicates: Sequence[Predicate]) -> set[str]:
    return {column for _table, column, _op, _value in predicates}


def _filter_values(predicate: Mapping[str, Any]) -> tuple[str, Any] | None:
    op = predicate.get("op")
    if op == "eq":
        return "in", [predicate.get("value")]
    if op == "in":
        values = predicate.get("values")
        return ("in", values) if isinstance(values, list) else None
    if op in ("ge", "lt"):
        return op, predicate.get("value")
    return None


def _holds(listed: Predicate, predicates: Sequence[Mapping[str, Any]],
           column_type: str | None) -> bool:
    _table, column, op, value = listed
    for predicate in predicates:
        if isinstance(predicate, Mapping) and predicate.get("column") == column:
            normalized = _filter_values(predicate)
            if normalized is None:
                continue
            filter_op, filter_value = normalized
            if op == "in" and filter_op == "in":
                if isinstance(value, list) and _same_value_set(value, filter_value, column_type):
                    return True
            elif op in ("ge", "lt") and filter_op == op \
                    and _same_literal(value, filter_value, column_type):
                return True
    return False


def _column_type(packs: Packs, table: str, column: str) -> str | None:
    for context in (packs.test.context, packs.train.context):
        try:
            declared = context.table(table)
        except Exception:
            declared = None
        if declared is None:
            continue
        for entry in declared.columns:
            if entry.name == column:
                return entry.type
    return None


def _scan_column_names(scan: Mapping[str, Any], packs: Packs) -> list[str] | None:
    table = (scan.get("params") or {}).get("table")
    if not isinstance(table, str):
        return None
    for context in (packs.test.context, packs.train.context):
        try:
            declared = context.table(table)
        except Exception:
            declared = None
        if declared is not None:
            names = [entry.name for entry in declared.columns]
            given = (scan.get("params") or {}).get("columns")
            if isinstance(given, list):
                names = [name for name in names if name in given]
            return names
    return None


def _advance_live(node: Mapping[str, Any], live: set[str], previous: str | None,
                  graph: _PlanGraph) -> set[str]:
    """The names of the base scan's columns still alive after this node."""

    op = node.get("op")
    params = node.get("params") or {}
    if op in ("filter", "sort", "limit"):
        return live
    if op == "project":
        rename = params.get("rename") or {}
        columns = params.get("columns") or []
        return {rename.get(column, column) for column in columns
                if isinstance(column, str) and column in live}
    if op == "derive":
        # A derived column is a new column, never the scanned one under a name it
        # may take from a column dropped before: the scanned names stay as they are.
        return set(live)
    if op == "aggregate":
        # AggregateParams.group_by is a list of column names; only the grouped
        # columns stay alive.  A measure is a new column even when it carries a
        # scanned column's name.
        groups = {name for name in params.get("group_by") or [] if isinstance(name, str)}
        return groups & live
    if op == "join":
        inputs = node.get("inputs") or []
        lane = 0
        if previous is not None and previous in inputs:
            lane = inputs.index(previous)
        if lane == 0:
            return set(live)
        aliases = params.get("right_aliases") or {}
        return {aliases.get(column, column) for column in live}
    if op in ("summarize", "synthesize"):
        return set()
    if op == "scan":
        given = params.get("columns")
        if isinstance(given, list):
            return {column for column in live if column in given}
        return set(live)
    return set(live)


def check_predicates(plans: Sequence[dict[str, Any]], materialized: Sequence[memory.Materialized],
                     listed: Sequence[Predicate], final_execution: Mapping[str, Any],
                     packs: Packs, case: GenerationInput) -> None:
    """The gate's PREDICATES step; raises Refusal on the first problem."""

    if not listed:
        return
    graph = _graph(plans, materialized)
    step_of_final = len(plans) - 1
    roots = [node for node in final_execution.get("roots") or []]
    not_run = set(final_execution.get("not_run") or [])
    targets = {node_id for node_id in roots if node_id not in not_run}
    if not targets:
        raise Refusal("PREDICATES no executed final relation")
    # 3. A between on a listed column anywhere in the chain is refused.
    listed_columns = _listed_columns_for(listed)
    for step_index, nodes in enumerate(graph.nodes):
        for node in nodes.values():
            if node.get("op") != "filter":
                continue
            for predicate in (node.get("params") or {}).get("predicates") or []:
                if isinstance(predicate, Mapping) and predicate.get("op") == "between" \
                        and predicate.get("column") in listed_columns:
                    raise Refusal(f"PREDICATES BETWEEN {predicate.get('column')}")
    # 1. Every listed table must have a scan that can reach an executed relation.
    tables = sorted({table for table, _column, _op, _value in listed})
    for table in tables:
        scans: list[tuple[int, str]] = []
        for step_index, nodes in enumerate(graph.nodes):
            for node_id, node in nodes.items():
                if node.get("op") == "scan" \
                        and (node.get("params") or {}).get("table") == table:
                    scans.append((step_index, node_id))
        reaching: list[list[tuple[int, str]]] = []
        for scan in scans:
            reaching.extend(_paths(graph, scan, targets))
        if not reaching:
            raise Refusal(f"PREDICATES NO_SCAN {table}")
        # 2. Every path must hold every listed predicate of that table on the
        #    column under its original name; a project that renames it ends it.
        for path in reaching:
            for entry in listed:
                if entry[0] != table:
                    continue
                _table, column, op, value = entry
                column_type = _column_type(packs, table, column)
                step_index, node_id = path[0]
                scan = graph.nodes[step_index][node_id]
                names = _scan_column_names(scan, packs)
                live = set(names) if names is not None else {column}
                live = _advance_live(scan, live, None, graph)
                held = False
                for offset, (step_index, node_id) in enumerate(path):
                    node = graph.nodes[step_index][node_id]
                    if offset:
                        previous = path[offset - 1][1]
                        live = _advance_live(node, live, previous, graph)
                    if node.get("op") == "filter" and column in live:
                        predicates = (node.get("params") or {}).get("predicates") or []
                        if _holds(entry, predicates, column_type):
                            held = True
                if not held:
                    raise Refusal(f"PREDICATES MISSING {table} {column} {op}")
    return


# -- the gate ------------------------------------------------------------------------

@dataclass
class GateResult:
    trajectory_id: str
    case_id: str
    seed: int | None
    verdict: str  # PASS | REFUSED
    reason: str | None
    attempts: list[int] = field(default_factory=list)
    blocks: list[int] = field(default_factory=list)
    checks: list[dict[str, Any]] = field(default_factory=list)
    parsed: ParsedTrajectory | None = None
    donates: bool = False


def _best_effort_counts(adapter_dir: Path) -> list[int]:
    counts: list[int] = []
    try:
        names = sorted(name for name in os.listdir(adapter_dir) if CALL_RE.match(name))
    except Exception:
        return counts
    for name in names:
        try:
            call = memory.loads_strict((adapter_dir / name).read_text(encoding="utf-8"))
            step = call.get("step") if isinstance(call, dict) else None
            if step is None:
                continue
            attempts = step.get("attempts") if isinstance(step, dict) else None
            counts.append(len(attempts) if isinstance(attempts, list) else 0)
        except Exception:
            counts.append(0)
    return counts


def _blocks(entry: Mapping[str, Any], case: GenerationInput) -> list[int]:
    """The added bytes of the block for step 1..3 from a completed entry."""

    steps: list[DemoStep] = []
    for step in entry["steps"]:
        materialized = step.get("materialized")
        if materialized is None:
            steps.append(DemoStep(step["step_index"], step["kind"],
                                  memory._compact(step["plan"]), None, (), None))
        else:
            steps.append(DemoStep(
                step["step_index"], step["kind"], memory._compact(step["plan"]),
                materialized["table"],
                tuple(f"{column['name']}:{column['type']}"
                      for column in materialized["columns"]),
                materialized["rows"]))
    demonstration = Demonstration(entry["demo_id"], entry["demo_id"], case.request,
                                  entry["structure"], tuple(steps))
    sizes = []
    for index in range(1, 4):
        text, _shown = memory.render_block(demonstration, index)
        sizes.append(memory.added_bytes(text))
    return sizes


def _entry(trajectory: ParsedTrajectory, case: GenerationInput, run_label: str,
           checked_at: str, verdicts_sha256: str, predicates_sha256: str) -> dict[str, Any]:
    steps = []
    for step in trajectory.steps:
        item: dict[str, Any] = {
            "step_index": step.step_index,
            "kind": step.kind,
            "plan": step.plan,
            "plan_sha256": step.plan_sha256,
        }
        if step.kind == "continue":
            relation = next((relation for relation in trajectory.materialized
                             if relation.step_index == step.step_index), None)
            if relation is None:
                raise Refusal(f"PLAN step {step.step_index} materialized nothing")
            item["materialized"] = {
                "table": relation.table,
                "columns": [{"name": column.name, "type": column.type,
                             "nullable": column.nullable} for column in relation.columns],
                "rows": step.observed_rows,
            }
        steps.append(item)
    return {
        "demo_id": case.case_id,
        "case": case.model_dump(mode="json"),
        "structure": memory.structure_label(case),
        "pool": {"split": "train", "retrieval_eligible": True},
        "steps": steps,
        "verification": {
            "verified": True,
            "leak_check": "ok",
            "checked_at": checked_at,
            "method": METHOD,
            "source": {
                "run_label": run_label,
                "trajectory_id": trajectory.trajectory_id,
                "seed": trajectory.seed,
                "attempts": [step.attempts for step in trajectory.steps],
                "call_files": [{"name": name, "sha256": digest}
                               for name, digest in trajectory.call_files],
                "reply_sha256": [step.reply_sha256 for step in trajectory.steps],
                "observed_rows": [step.observed_rows for step in trajectory.steps],
                "verdicts_sha256": verdicts_sha256,
                "predicates_sha256": predicates_sha256,
            },
        },
    }


def gate_trajectory(run_dir: Path | str, plan_entry: Mapping[str, Any], packs: Packs,
                    verdicts: Mapping[str, Any], predicates: Mapping[str, Sequence[Predicate]],
                    run_label: str, checked_at: str, verdicts_sha256: str,
                    predicates_sha256: str) -> GateResult:
    """The whole gate of one trajectory, in the page's order.

    Every assessable gate is recorded (``ok`` true/false, or None when an
    earlier failure leaves it unassessable); the reason is the first failing one
    in the page's order."""

    order = ["NOT_FINAL", "RECORD", "VERDICT_MISMATCH", "TABLES", "ROLES",
             "PLAN", "PREDICATES", "LEAK", "BLOCK"]
    trajectory_id = plan_entry.get("id")
    if not isinstance(trajectory_id, str):
        raise InputError("run plan trajectory has no id")
    case_id, seed = plan_entry.get("case_id"), plan_entry.get("seed")
    result = GateResult(trajectory_id, case_id if isinstance(case_id, str) else "",
                        seed if type(seed) is int else None, "REFUSED", None)
    result.attempts = _best_effort_counts(_entry_of(Path(run_dir), trajectory_id))
    failures: dict[str, str] = {}

    def record(gate: str, ok: bool | None, detail: str | None = None) -> None:
        result.checks.append({"gate": gate, "ok": ok, "detail": detail})

    def not_assessed(gate: str, why: str) -> None:
        record(gate, None, "skipped: " + why)

    def fail(gate: str, reason: str) -> None:
        failures[gate] = reason
        record(gate, False, reason)

    # 1. NOT_FINAL
    try:
        summary = memory.loads_strict(
            (_entry_of(Path(run_dir), trajectory_id) / "trajectory.json")
            .read_text(encoding="utf-8"))
    except Exception:
        summary = None
    stop = summary.get("adapter_stop_reason") if isinstance(summary, dict) else None
    if stop != "final":
        fail("NOT_FINAL", f"NOT_FINAL {stop if stop is not None else 'unreadable'}")
        for gate in order[1:]:
            not_assessed(gate, "NOT_FINAL")
    else:
        record("NOT_FINAL", True)

    # 2. RECORD and VERDICT_MISMATCH
    parsed = None
    if "NOT_FINAL" in failures:
        pass
    else:
        try:
            parsed = _model_steps_from_adapter(Path(run_dir), trajectory_id)
        except Refusal as refusal:
            fail("RECORD", refusal.reason)
            for gate in order[2:]:
                not_assessed(gate, "RECORD")
        else:
            result.parsed = parsed
            result.attempts = [step.attempts for step in parsed.steps]
            record("RECORD", True, f"steps={len(parsed.steps)}")
            verdict = verdicts.get("trajectories", {}).get(trajectory_id)
            mismatch = None
            if parsed.case_id != case_id or parsed.seed != seed:
                mismatch = "plan names another case or seed"
            elif not isinstance(verdict, Mapping):
                mismatch = "no verdict for the trajectory"
            elif verdict.get("case_id") != parsed.case_id or verdict.get("seed") != parsed.seed:
                mismatch = "verdict names another case or seed"
            elif verdict.get("final_step") != parsed.steps[-1].step_index:
                mismatch = "final_step differs from the record"
            if mismatch is not None:
                fail("VERDICT_MISMATCH", "VERDICT_MISMATCH " + mismatch)
            else:
                record("VERDICT_MISMATCH", True)

            # 3. TABLES and ROLES
            if isinstance(verdict, Mapping):
                if verdict.get("agrees") is True:
                    record("TABLES", True)
                else:
                    fail("TABLES", "TABLES the final tables do not agree")
                roles = verdict.get("roles") if isinstance(verdict.get("roles"), Mapping) else {}
                others = sorted(name for name, role in roles.items() if role == "other")
                if others:
                    fail("ROLES", "ROLES " + ",".join(others))
                else:
                    record("ROLES", True)
            else:
                not_assessed("TABLES", "no verdict")
                not_assessed("ROLES", "no verdict")

            # 4. PLAN
            case = packs.train_cases.get(parsed.case_id)
            if case is None:
                raise InputError(f"unknown case {parsed.case_id}")
            materialized: list[memory.Materialized] = []
            plan_reason = None
            try:
                for step in parsed.steps:
                    validation = validate_step(step.plan, case,
                                               step_context(packs.test.context, materialized),
                                               step_index=step.step_index)
                    if not validation.valid:
                        codes = ",".join(validation.issue_codes()) or validation.layer
                        plan_reason = f"PLAN step {step.step_index} {codes}"
                        break
                    expected = "final" if step is parsed.steps[-1] else "continue"
                    if validation.kind != expected or step.kind != validation.kind:
                        plan_reason = f"PLAN step {step.step_index} kind {validation.kind}"
                        break
                    if step.kind == "continue":
                        relation = validation.materialized
                        compiled = step.compiled[0]
                        if relation is None or compiled.get("node_id") != relation.from_node \
                                or compiled.get("op_id") != f"s{step.step_index}_{relation.name}":
                            plan_reason = f"PLAN step {step.step_index} compiled relation differs"
                            break
                        materialized.append(relation)
            except Exception as exc:  # noqa: BLE001
                plan_reason = f"PLAN step {parsed.steps[len(materialized)].step_index} {type(exc).__name__}"
            if plan_reason is not None:
                fail("PLAN", plan_reason)
                for gate in ("PREDICATES", "LEAK", "BLOCK"):
                    not_assessed(gate, "PLAN")
            else:
                parsed.materialized = materialized
                record("PLAN", True)
                entry = _entry(parsed, case, run_label, checked_at,
                               verdicts_sha256, predicates_sha256)
                sizes = _blocks(entry, case)
                parsed.blocks = sizes
                result.blocks = sizes

                # 5. PREDICATES
                try:
                    check_predicates([step.plan for step in parsed.steps], materialized,
                                     list(predicates.get(parsed.case_id) or ()),
                                     parsed.steps[-1].execution, packs, case)
                except Refusal as refusal:
                    fail("PREDICATES", refusal.reason)
                except Exception as exc:  # noqa: BLE001
                    fail("PREDICATES", f"PREDICATES {type(exc).__name__}")
                else:
                    record("PREDICATES", True)

                # 6. LEAK
                codes = memory.leak_findings(entry, packs.test.dev_cases,
                                             context=packs.test.context)
                if not codes:
                    codes = memory.line_break_findings(entry)
                if codes:
                    fail("LEAK", "LEAK " + ",".join(codes))
                else:
                    record("LEAK", True)

                # 7. BLOCK
                over = [(index + 1, size) for index, size in enumerate(sizes)
                        if size > MEMORY_BLOCK_MAX_BYTES]
                if over:
                    fail("BLOCK", "BLOCK " + ",".join(
                        f"{index}:{size}" for index, size in over))
                else:
                    record("BLOCK", True, "added_bytes="
                           + "/".join(str(size) for size in sizes))

    first = next((gate for gate in order if gate in failures), None)
    result.verdict = "PASS" if first is None else "REFUSED"
    result.reason = failures.get(first) if first is not None else None
    result.donates = first is None
    if not result.blocks:
        result.blocks = [0, 0, 0]
    return result


# -- the tool ------------------------------------------------------------------------

@dataclass
class WritebackResult:
    exit_code: int
    lines: list[str]
    report: dict[str, Any]


def execute(*, run: Path | str, train_pack: Path | str, test_pack: Path | str,
            verdicts: Path | str, predicates: Path | str, run_label: str,
            out: Path | str, checked_at: str | None = None) -> WritebackResult:
    """Read the run, gate every model trajectory, choose one entry per donor,
    write the report and the frozen pool pack, and build the store once."""

    if not isinstance(run_label, str) or not RUN_LABEL_RE.match(run_label):
        raise InputError("run label is malformed")
    stamp = _checked_at(checked_at)
    out_path = Path(out)
    if out_path.exists() or out_path.is_symlink():
        raise InputError("--out already exists")
    run_dir = Path(run)
    if not run_dir.is_dir():
        raise InputError("run directory missing")
    packs = load_packs(train_pack, test_pack)
    plan = load_plan(run_dir)
    verdicts_payload, verdicts_sha256 = load_verdicts(verdicts)
    donors = sorted(packs.train_cases)
    predicate_map, predicates_sha256 = load_predicates(predicates, donors)

    results: list[GateResult] = []
    seen: set[str] = set()
    model_entries: list[Mapping[str, Any]] = []
    for entry in plan["trajectories"]:
        if not isinstance(entry, Mapping):
            raise InputError("run plan entry is malformed")
        if entry.get("mode") != "model":
            continue
        trajectory_id = entry.get("id")
        if not isinstance(trajectory_id, str) or trajectory_id in seen:
            raise InputError("run plan has a duplicate or unnamed trajectory")
        seen.add(trajectory_id)
        if entry.get("case_id") not in packs.train_cases:
            raise InputError(f"unknown case {entry.get('case_id')}")
        model_entries.append(entry)
        results.append(gate_trajectory(run_dir, entry, packs, verdicts_payload, predicate_map,
                                       run_label, stamp, verdicts_sha256, predicates_sha256))

    # One entry per request: the passing trajectory with the lower seed.
    chosen: dict[str, GateResult] = {}
    for donor in donors:
        passing = [item for item in results if item.case_id == donor and item.donates]
        if not passing:
            continue
        passing.sort(key=lambda item: (item.seed if item.seed is not None else 10 ** 9,
                                       item.trajectory_id))
        chosen[donor] = passing[0]
    entries: list[dict[str, Any]] = []
    for donor in sorted(chosen):
        item = chosen[donor]
        case_dict = _entry(item.parsed, packs.train_cases[donor], run_label, stamp,
                           verdicts_sha256, predicates_sha256)
        entries.append(case_dict)
    entries.sort(key=lambda entry: entry["demo_id"])

    lines: list[str] = []
    for item in results:
        attempts = "/".join(str(count) for count in item.attempts) or "0"
        blocks = "/".join(str(size) for size in (item.blocks or [0, 0, 0]))
        suffix = "PASS" if item.verdict == "PASS" else f"REFUSED {item.reason}"
        lines.append(f"WRITEBACK {item.trajectory_id} {suffix} attempts={attempts} blocks={blocks}")
    for donor in donors:
        chosen_id = chosen[donor].trajectory_id if donor in chosen else "none"
        lines.append(f"WRITEBACK_REQUEST {donor} {chosen_id}")
    lines.append(f"WRITEBACK_DONE entries={len(entries)} requests={len(donors)} "
                 f"trajectories={len(results)}")

    report: dict[str, Any] = {
        "version": VERSION,
        "run_label": run_label,
        "checked_at": stamp,
        "verdicts_sha256": verdicts_sha256,
        "predicates_sha256": predicates_sha256,
        "trajectories": [
            {
                "trajectory_id": item.trajectory_id,
                "case_id": item.case_id,
                "seed": item.seed,
                "verdict": item.verdict,
                "reason": item.reason,
                "attempts": item.attempts,
                "blocks": item.blocks,
                "checks": item.checks,
            }
            for item in results
        ],
        "requests": [{"case_id": donor,
                      "trajectory_id": chosen[donor].trajectory_id if donor in chosen else None}
                     for donor in donors],
        "entries": [
            {"demo_id": entry["demo_id"],
             "trajectory_id": entry["verification"]["source"]["trajectory_id"],
             "seed": entry["verification"]["source"]["seed"]}
            for entry in entries
        ],
    }

    out_path.mkdir(parents=True)
    pool_dir = out_path / "pool-pack"
    written: dict[str, Any] | None = None
    if entries:
        collection = {
            "schema_version": DEMO_COLLECTION_SCHEMA,
            "context_ref": packs.test.context.context_id,
            "context_sha256": packs.test.context_sha256,
            "binding_sha256": packs.test.binding_sha256,
            "demonstrations": entries,
        }
        pool_dir.mkdir()
        demonstrations = pool_dir / "demonstrations.json"
        _write_json(demonstrations, collection, sort_keys=False)
        digest = _sha256_file(demonstrations)
        _write_text(pool_dir / "FREEZE.txt", f"{digest}  demonstrations.json\n")
        scratch = out_path / ".scratch"
        scratch.mkdir()
        store = scratch / "pool.sqlite"
        ok, record, build_lines = memory.build_store(
            demonstrations, pool_dir / "FREEZE.txt", packs.test_dir, store,
            expect=len(entries), same_structure=True)
        written = {"ok": bool(ok), "reason": record.get("reason"),
                   "lines": list(build_lines)}
        if not ok:
            _remove_tree(pool_dir)
            _remove_tree(scratch)
            report["build"] = written
            _write_reports(out_path, report, lines)
            return WritebackResult(1, [f"WRITEBACK_FAIL BUILD {record.get('reason')}"]
                                   + lines, report)
        _remove_tree(scratch)
        report["build"] = {"ok": True, "episodes": len(record.get("episode_ids") or []),
                           "content_sha256": record.get("content_sha256")}
    _write_reports(out_path, report, lines)
    return WritebackResult(0, lines, report)


def _remove_tree(path: Path) -> None:
    import shutil

    shutil.rmtree(path, ignore_errors=True)


def _write_reports(out: Path, report: Mapping[str, Any], lines: Sequence[str]) -> None:
    _write_text(out / "gate-report.txt",
                "\n".join(_report_lines(report, lines)) + "\n")
    _write_json(out / "gate-report.json", dict(report), sort_keys=True)


def _report_lines(report: Mapping[str, Any], lines: Sequence[str]) -> list[str]:
    text = [f"chain10 writeback {report.get('run_label')}",
            f"checked_at {report.get('checked_at')}",
            f"verdicts_sha256 {report.get('verdicts_sha256')}",
            f"predicates_sha256 {report.get('predicates_sha256')}"]
    for item in report.get("trajectories") or []:
        text.append(f"trajectory {item.get('trajectory_id')} case {item.get('case_id')} "
                    f"seed {item.get('seed')}: {item.get('verdict')}"
                    + ("" if item.get("reason") is None else f" {item.get('reason')}"))
        for check in item.get("checks") or []:
            if check.get("ok") is None:
                text.append(f"  check {check.get('gate')}: not assessed "
                            f"({check.get('detail')})")
            else:
                text.append(f"  check {check.get('gate')}: "
                            + ("ok" if check.get("ok") else f"fail {check.get('detail')}"))
    return text + list(lines)
