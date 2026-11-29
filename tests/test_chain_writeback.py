"""Release chain10: the same-structure switch, the expected choices and the write-back.

The write-back tests read made-up records (tickers ZZA/ZZB of the chain9
fixtures, and a made-up ZZQ development case) through the real reader and gate;
the predicates tests use made-up plans on the scripted case's tables. No text of
a release-chain10 development case stands in this file.
"""

from __future__ import annotations

import copy
import hashlib
import json
import sys
import types
from pathlib import Path

import pytest

from analytics_agent.chain import memory, writeback
from analytics_agent.chain.sqlcompile import execution_plan
from analytics_agent.chain.step import step_context, validate_step
from analytics_agent.dynamic.models import GenerationInput

from chain_support import PACK_DIR, lit, operator_case, require_pack

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "chain9-memory"
ZZA = "demo-v01-zza-july-swing"
ZZB = "demo-v01-zzb-pair-bars"
DEV_REQUEST = "Count the September bars for ZZQ and report a made-up tally."


# -- the chain9 memory fixtures (made-up tickers ZZA and ZZB) -------------------------

def fixture_collection() -> dict:
    return json.loads((FIXTURES / "demonstrations.json").read_text("utf-8"))


def demos() -> dict:
    return {entry["demo_id"]: entry for entry in fixture_collection()["demonstrations"]}


def write_collection(directory: Path, collection: dict) -> tuple[Path, Path]:
    directory.mkdir(parents=True, exist_ok=True)
    data = directory / "demonstrations.json"
    data.write_text(json.dumps(collection, indent=2, ensure_ascii=False) + "\n", "utf-8")
    freeze = directory / "FREEZE.txt"
    freeze.write_text(hashlib.sha256(data.read_bytes()).hexdigest() + "  demonstrations.json\n",
                      "utf-8")
    return data, freeze


def pool(tmp_path: Path) -> Path:
    require_pack()
    data, freeze = write_collection(tmp_path / "pool-data", fixture_collection())
    store = tmp_path / "pool.sqlite"
    ok, record, lines = memory.build_store(data, freeze, PACK_DIR, store, 2)
    assert ok, lines
    return store


def query_case(request: str) -> GenerationInput:
    raw = copy.deepcopy(demos()[ZZA]["case"])
    raw["case_id"] = "zz-query"
    raw["request"] = request
    return GenerationInput.model_validate(raw)


def two_symbol_query() -> GenerationInput:
    raw = copy.deepcopy(demos()[ZZA]["case"])
    raw["case_id"] = "zz-two"
    raw["request"] = ("For ZZA and ZZB in [2025-07-01T00:00:00Z, 2025-08-01T00:00:00Z), "
                      "find the highest and the lowest observed close.")
    raw["allowed_inputs"][0]["binding"] = {"kind": "literal_list", "values": ["ZZA", "ZZB"]}
    return GenerationInput.model_validate(raw)


def other_structure_query() -> GenerationInput:
    """The ZZA request with a text output: structure_label is ``other``."""

    raw = copy.deepcopy(demos()[ZZA]["case"])
    raw["case_id"] = "zz-other"
    raw["request"] = ("For ZZA in [2025-07-01T00:00:00Z, 2025-08-01T00:00:00Z), a made-up "
                      "question about bars.")
    raw["output_needs"].append({"name": "note", "description": "A made-up note.",
                                "format": "text", "nullable": True})
    return GenerationInput.model_validate(raw)


def choose(store: Path, cases: dict, **kwargs) -> memory.MemoryStart:
    pack = require_pack()
    return memory.open_and_choose(store, context=pack.context, pack_cases=pack.cases,
                                  pack_dir=PACK_DIR, cases_by_trajectory=cases, **kwargs)


def ranker(workdir: Path, **options: str) -> memory.RankerSpec:
    return memory.RankerSpec("fake", sys.executable, str(FIXTURES / "fake-ranker.py"),
                             {key: str(value) for key, value in options.items()}, str(workdir))


# -- Part A: the same structure only -------------------------------------------------

def test_the_switch_filters_another_structure_and_takes_the_next(tmp_path: Path) -> None:
    store = pool(tmp_path)
    case = two_symbol_query()
    off = choose(store, {"t1": case}).choices["t1"]
    assert off.status == "chosen" and off.demonstration.demo_id == ZZA
    assert off.record().get("structure") is None
    start = choose(store, {"t1": case}, same_structure=True)
    choice = start.choices["t1"]
    assert choice.status == "chosen" and choice.demonstration.demo_id == ZZB
    assert choice.structure == "bars-two-symbols"
    assert (ZZA, "OTHER_STRUCTURE") in choice.filtered
    assert choice.record()["structure"] == "bars-two-symbols"
    assert start.record()["same_structure"] is True
    assert "same structure" in start.lines()[0]
    assert start.record()["version"] == memory.MEMORY_VERSION


def test_the_switch_off_keeps_todays_record_and_line(tmp_path: Path) -> None:
    store = pool(tmp_path)
    start = choose(store, {"t1": query_case("For ZZA, a made-up question about bars.")})
    record = start.record()
    assert "same_structure" not in record
    assert "structure" not in record["choices"]["t1"]
    assert "same structure" not in start.lines()[0]


def test_a_case_labelled_other_never_gets_an_example(tmp_path: Path) -> None:
    store = pool(tmp_path)
    case = other_structure_query()
    assert memory.structure_label(case) == "other"
    choice = choose(store, {"t1": case}, same_structure=True).choices["t1"]
    assert choice.status == "no_example"
    assert choice.reason == "NO_SAME_STRUCTURE"
    assert [reason for _episode, reason in choice.filtered] == ["OTHER_STRUCTURE"] * len(
        choice.filtered)
    assert choice.record()["structure"] == "other"
    # Without the switch the same case may still take a demonstration.
    assert choose(store, {"t1": case}).choices["t1"].status == "chosen"


def test_the_ranker_path_filters_the_same_way(tmp_path: Path) -> None:
    store = pool(tmp_path)
    spec = ranker(tmp_path / "by-order", scores=f"{ZZA}:2.0")
    case = two_symbol_query()
    start = memory.open_and_choose(store, context=require_pack().context,
                                   pack_cases=require_pack().cases, pack_dir=PACK_DIR,
                                   cases_by_trajectory={"t1": case}, ranker=spec,
                                   same_structure=True)
    choice = start.choices["t1"]
    assert choice.status == "chosen" and choice.demonstration.demo_id == ZZB
    assert [entry[0] for entry in choice.ranking][0] == ZZA  # the ranking named ZZA first
    assert (ZZA, "OTHER_STRUCTURE") in choice.filtered
    assert choice.record()["structure"] == "bars-two-symbols"
    assert start.record()["same_structure"] is True


def test_build_store_dev_table_with_the_switch(tmp_path: Path) -> None:
    data, freeze = write_collection(tmp_path / "data", fixture_collection())
    off_store, on_store = tmp_path / "off.sqlite", tmp_path / "on.sqlite"
    off_ok, off_record, off_lines = memory.build_store(data, freeze, PACK_DIR, off_store, 2)
    on_ok, on_record, on_lines = memory.build_store(
        data, freeze, PACK_DIR, on_store, 2, same_structure=True)
    assert off_ok and on_ok, (off_lines, on_lines)
    assert set(off_record["dev_queries"]) == set(on_record["dev_queries"])
    case = require_pack().cases["dev-v02-f2-pair-aapl-nvda"]
    chosen = on_record["dev_queries"][case.case_id]["chosen"]
    assert chosen == ZZB  # the pair case takes the pair demonstration now
    assert off_record["dev_queries"][case.case_id]["chosen"] == ZZA


def test_the_adapter_option_needs_memory_on() -> None:
    from analytics_agent.chain.adapter import build_parser

    parser = build_parser()
    argv = ["--token-file", "/tmp/x", "--pack-dir", "/tmp/p", "--trajectories", "/tmp/t",
            "--record-dir", "/tmp/r", "--port-file", "/tmp/port"]
    assert not hasattr(parser.parse_args(argv), "memory_same_structure")
    parsed = parser.parse_args(argv + ["--memory", "on", "--memory-store", "/tmp/s",
                                       "--memory-same-structure"])
    assert parsed.memory_same_structure is True
    from analytics_agent.chain import adapter

    with pytest.raises(SystemExit) as caught:
        adapter.main(argv + ["--memory-same-structure", "--token-file", "/tmp/none",
                             "--pack-dir", "/tmp/none", "--trajectories", "/tmp/none.json",
                             "--record-dir", "/tmp/none-dir", "--port-file", "/tmp/none.port"])
    assert caught.value.code == 2


# -- Part B: the explicit pool, the expected choices ---------------------------------

def expected_file(path: Path, choices: dict) -> Path:
    path.write_text(json.dumps({"version": memory.EXPECTED_VERSION, "choices": choices}),
                    encoding="utf-8")
    return path


def test_check_expected_record(tmp_path: Path) -> None:
    data, freeze = write_collection(tmp_path / "data", fixture_collection())
    store = tmp_path / "pool.sqlite"
    ok, record, lines = memory.build_store(data, freeze, PACK_DIR, store, 2)
    assert ok, lines
    record_path = tmp_path / "pool.json"
    record_path.write_text(json.dumps(record), encoding="utf-8")
    choices = {case_id: entry["chosen"] for case_id, entry in record["dev_queries"].items()}
    good = expected_file(tmp_path / "good.json", choices)
    assert memory.check_expected_record(record_path, good, PACK_DIR) == (
        True, f"MEMORY_EXPECTED_OK cases={len(choices)} with_example={len(choices)}")
    worse = expected_file(tmp_path / "worse.json", dict(choices, **{next(iter(choices)): None}))
    assert memory.check_expected_record(record_path, worse, PACK_DIR) == (
        False, f"MEMORY_EXPECTED_FAIL DIFFERENT {next(iter(choices))}")
    wrong = expected_file(tmp_path / "wrong.json", {"zz-not-a-case": None})
    assert memory.check_expected_record(record_path, wrong, PACK_DIR)[1] == \
        "MEMORY_EXPECTED_FAIL CASES"
    assert memory.check_expected_record(record_path, tmp_path / "missing.json", PACK_DIR)[1] == \
        "MEMORY_EXPECTED_FAIL RECORD"
    bad_version = tmp_path / "bad-version.json"
    bad_version.write_text(json.dumps({"version": "x", "choices": choices}), encoding="utf-8")
    assert memory.check_expected_record(record_path, bad_version, PACK_DIR)[1] == \
        "MEMORY_EXPECTED_FAIL VERSION"
    unreadable = tmp_path / "unreadable.json"
    unreadable.write_text("{", encoding="utf-8")
    assert memory.check_expected_record(record_path, unreadable, PACK_DIR)[1] == \
        "MEMORY_EXPECTED_FAIL RECORD"


def test_check_expected_start(tmp_path: Path) -> None:
    store = pool(tmp_path)
    pack = require_pack()
    zzb_raw = copy.deepcopy(demos()[ZZB]["case"])
    zzb_raw["case_id"] = "zz-zzb-query"
    zzb_raw["request"] = ("For ZZA and ZZB in [2025-07-01T00:00:00Z, 2025-08-01T00:00:00Z), "
                          "a made-up pair question.")
    zzb_case = GenerationInput.model_validate(zzb_raw)
    news_case = pack.cases["dev-v02-f1-news-lite"]
    cases = {"t-zzb": zzb_case, "t-news": news_case}
    start = memory.open_and_choose(store, context=pack.context, pack_cases=pack.cases,
                                   pack_dir=PACK_DIR, cases_by_trajectory=cases,
                                   same_structure=True)
    memory_path = tmp_path / "memory.json"
    memory_path.write_text(json.dumps(start.record()), encoding="utf-8")
    plan_path = tmp_path / "plan.json"
    plan_path.write_text(json.dumps({"trajectories": [
        {"id": "t-zzb", "case_id": zzb_case.case_id, "seed": 0, "mode": "model"},
        {"id": "t-news", "case_id": news_case.case_id, "seed": 1, "mode": "model"},
        {"id": "scripted", "case_id": "chain-scripted-aapl-feb", "seed": 0, "mode": "scripted"},
    ]}), encoding="utf-8")
    expected = expected_file(tmp_path / "expected.json", {
        zzb_case.case_id: ZZB, news_case.case_id: None})
    assert memory.check_expected_start(memory_path, plan_path, expected) == (
        True, "MEMORY_EXPECTED_OK trajectories=2 with_example=1")
    wrong = expected_file(tmp_path / "wrong.json", {zzb_case.case_id: None,
                                                    news_case.case_id: None})
    assert memory.check_expected_start(memory_path, plan_path, wrong) == (
        False, "MEMORY_EXPECTED_FAIL DIFFERENT t-zzb")

    # store status, store sha256 and the switch are checked too
    record = start.record()
    for patch, reason in (({"store_status": "missing"}, "MEMORY_EXPECTED_FAIL STORE status"),
                          ({"store_sha256_before": None}, "MEMORY_EXPECTED_FAIL STORE sha256"),
                          ({"same_structure": False}, "MEMORY_EXPECTED_FAIL SAME_STRUCTURE")):
        changed = dict(record, **patch)
        memory_path.write_text(json.dumps(changed), encoding="utf-8")
        assert memory.check_expected_start(memory_path, plan_path, expected) == (False, reason)
    memory_path.write_text(json.dumps(record), encoding="utf-8")
    case_missing = expected_file(tmp_path / "case-missing.json", {zzb_case.case_id: ZZB})
    assert memory.check_expected_start(memory_path, plan_path, case_missing)[1] == \
        "MEMORY_EXPECTED_FAIL CASES"


def test_a_build_refuses_another_demonstrations_sha(tmp_path: Path) -> None:
    data, freeze = write_collection(tmp_path / "data", fixture_collection())
    store = tmp_path / "pool.sqlite"
    ok, record, lines = memory.build_store(
        data, freeze, PACK_DIR, store, 2, demonstrations_sha256="0" * 64)
    assert not ok
    assert record["reason"] == "DEMONSTRATIONS_SHA256"
    assert lines[-1] == "MEMORY_STORE_FAIL DEMONSTRATIONS_SHA256"
    assert not store.exists()


def test_the_check_expected_command_line(tmp_path: Path) -> None:
    import subprocess

    data, freeze = write_collection(tmp_path / "data", fixture_collection())
    store = tmp_path / "pool.sqlite"
    ok, record, lines = memory.build_store(data, freeze, PACK_DIR, store, 2)
    assert ok, lines
    record_path = tmp_path / "pool.json"
    record_path.write_text(json.dumps(record), encoding="utf-8")
    expected = expected_file(tmp_path / "expected.json",
                             {case_id: entry["chosen"]
                              for case_id, entry in record["dev_queries"].items()})
    command = [sys.executable, str(Path(__file__).resolve().parents[1]
                                   / "deploy" / "soc" / "stack" / "chain-memory.py"),
               "check-expected", "--agent-src", str(Path(__file__).resolve().parents[1] / "src"),
               "--record", str(record_path), "--expected", str(expected),
               "--pack-dir", str(PACK_DIR)]
    done = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          universal_newlines=True)
    assert done.returncode == 0, done.stderr
    assert done.stdout.startswith("MEMORY_EXPECTED_OK cases=")
    done = subprocess.run(command[:-2], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          universal_newlines=True)
    assert done.returncode == 2


# -- Part C: the predicates gate -----------------------------------------------------

def _scan(node_id: str, table: str, columns=None) -> dict:
    params = {"op": "scan", "table": table}
    if columns is not None:
        params["columns"] = columns
    return {"node_id": node_id, "op": "scan", "inputs": [], "params": params}


def _filter(node_id: str, source: str, predicates: list[dict]) -> dict:
    return {"node_id": node_id, "op": "filter", "inputs": [source],
            "params": {"op": "filter", "predicates": predicates}}


def _project(node_id: str, source: str, columns: list[str], rename=None) -> dict:
    params = {"op": "project", "columns": columns}
    if rename is not None:
        params["rename"] = rename
    return {"node_id": node_id, "op": "project", "inputs": [source], "params": params}


def _join(node_id: str, left: str, right: str) -> dict:
    return {"node_id": node_id, "op": "join", "inputs": [left, right],
            "params": {"op": "join", "how": "inner", "keys": []}}


def _packs_for_types():
    pack = require_pack()
    context = pack.context
    return types.SimpleNamespace(test=types.SimpleNamespace(context=context),
                                 train=types.SimpleNamespace(context=context))


def _relation(step_index: int, name: str, from_node: str):
    return memory.Materialized(step_index, name, from_node, [])


def _predicates(plans, materialized, listed, roots, not_run=()):
    writeback.check_predicates(
        plans, materialized, listed,
        {"roots": list(roots), "not_run": list(not_run)},
        _packs_for_types(), operator_case(require_pack()))


OHLC = "demo.fact_ohlc_10m"
FEB_GE = ("timestamp", "ge", "2025-02-01T00:00:00Z")
FEB_LT = ("timestamp", "lt", "2025-03-01T00:00:00Z")


def _feb_filter(node_id: str = "feb", source: str = "bars") -> dict:
    return _filter(node_id, source, [
        {"column": "symbol", "op": "eq", "value": "AAPL"},
        {"column": "timestamp", "op": "ge", "value": "2025-02-01T00:00:00Z"},
        {"column": "timestamp", "op": "lt", "value": "2025-03-01T00:00:00Z"},
    ])


def test_a_predicate_in_the_step_before_is_held_through_the_chain_table() -> None:
    plans = [
        {"nodes": [_scan("bars", OHLC), _feb_filter()]},
        {"nodes": [_scan("again", "chain.s1_feb"), _project("done", "again", ["symbol"])]},
    ]
    listed = [(OHLC, *FEB_GE), (OHLC, *FEB_LT)]
    _predicates(plans, [_relation(1, "feb", "feb")], listed, ["done"])


def test_a_missing_end_is_refused() -> None:
    plans = [{"nodes": [_scan("bars", OHLC), _feb_filter()]}]
    listed = [(OHLC, *FEB_GE), (OHLC, "timestamp", "lt", "2025-03-02T00:00:00Z")]
    with pytest.raises(writeback.Refusal) as caught:
        _predicates(plans, [], listed, ["feb"])
    assert str(caught.value) == "PREDICATES MISSING demo.fact_ohlc_10m timestamp lt"


def test_in_compares_as_a_set_and_eq_as_a_one_element_in() -> None:
    plans = [{"nodes": [
        _scan("bars", OHLC),
        _filter("one", "bars", [{"column": "symbol", "op": "in", "values": ["ZZB", "ZZA"]},
                                {"column": "symbol", "op": "eq", "value": "ZZA"}]),
    ]}]
    _predicates(plans, [], [(OHLC, "symbol", "in", ["ZZA", "ZZB"])], ["one"])
    _predicates(plans, [], [(OHLC, "symbol", "in", ["ZZA"])], ["one"])


def test_a_between_on_a_listed_column_anywhere_is_refused() -> None:
    plans = [{"nodes": [
        _scan("bars", OHLC),
        _filter("feb", "bars", [{"column": "timestamp", "op": "between",
                                 "values": ["2025-02-01T00:00:00Z", "2025-03-01T00:00:00Z"]}]),
    ]}]
    with pytest.raises(writeback.Refusal) as caught:
        _predicates(plans, [], [(OHLC, *FEB_GE)], ["feb"])
    assert str(caught.value) == "PREDICATES BETWEEN timestamp"


def test_a_project_that_renames_the_column_ends_its_life() -> None:
    plans = [{"nodes": [
        _scan("bars", OHLC),
        _project("renamed", "bars", ["symbol", "timestamp"], {"timestamp": "seen_at"}),
        _filter("after", "renamed", [{"column": "seen_at", "op": "ge",
                                      "value": "2025-02-01T00:00:00Z"}]),
    ]}]
    with pytest.raises(writeback.Refusal) as caught:
        _predicates(plans, [], [(OHLC, *FEB_GE)], ["after"])
    assert "PREDICATES MISSING" in str(caught.value)


def test_two_branches_of_which_one_lacks_the_predicate_is_refused() -> None:
    plans = [{"nodes": [
        _scan("a", OHLC), _feb_filter("fa", "a"),
        _scan("b", OHLC), _filter("fb", "b", [{"column": "symbol", "op": "eq", "value": "AAPL"}]),
        _join("both", "fa", "fb"),
    ]}]
    with pytest.raises(writeback.Refusal) as caught:
        _predicates(plans, [], [(OHLC, *FEB_GE), (OHLC, *FEB_LT)], ["both"])
    assert "PREDICATES MISSING" in str(caught.value)


def test_a_filter_after_a_join_holds_the_predicate() -> None:
    plans = [{"nodes": [
        _scan("a", OHLC), _scan("b", OHLC), _join("both", "a", "b"),
        _feb_filter("fa", "both"),
    ]}]
    _predicates(plans, [], [(OHLC, *FEB_GE), (OHLC, *FEB_LT)], ["fa"])


def test_a_scan_that_does_not_reach_an_executed_relation_does_not_count() -> None:
    plans = [{"nodes": [
        _scan("live", OHLC), _feb_filter("feb", "live"),
        _scan("dead", "demo.fact_news-metadata"),
    ]}]
    # The dead scan is not on a path to the executed relation and is no reason;
    # but a listed table with no reaching scan is refused as NO_SCAN.
    _predicates(plans, [], [(OHLC, *FEB_GE), (OHLC, *FEB_LT)], ["feb"])
    with pytest.raises(writeback.Refusal) as caught:
        _predicates(plans, [], [("demo.fact_news-metadata", "publishedDate", "ge",
                                 "2025-02-01T00:00:00")], ["feb"])
    assert str(caught.value) == "PREDICATES NO_SCAN demo.fact_news-metadata"


def test_a_not_run_root_is_not_an_executed_relation() -> None:
    plans = [{"nodes": [_scan("bars", OHLC), _feb_filter()]}]
    with pytest.raises(writeback.Refusal) as caught:
        _predicates(plans, [], [(OHLC, *FEB_GE)], ["feb"], not_run=["feb"])
    assert str(caught.value) == "PREDICATES no executed final relation"


def test_a_timestamp_literal_is_compared_as_an_instant() -> None:
    plans = [{"nodes": [
        _scan("bars", OHLC),
        _filter("feb", "bars", [{"column": "timestamp", "op": "ge",
                                 "value": "2025-02-01T00:00:00+00:00"}]),
    ]}]
    _predicates(plans, [], [(OHLC, "timestamp", "ge", "2025-02-01T00:00:00Z")], ["feb"])


# -- Part C: a made-up run and the gate ----------------------------------------------

def make_packs(tmp_path: Path, dev_request: str = DEV_REQUEST) -> dict:
    context = require_pack().context
    base = {"context.json": (PACK_DIR / "context.json").read_bytes(),
            "physical-binding.json": (PACK_DIR / "physical-binding.json").read_bytes()}
    zza = copy.deepcopy(demos()[ZZA]["case"])
    zzb = copy.deepcopy(demos()[ZZB]["case"])
    dev = copy.deepcopy(zza)
    dev["case_id"] = "dev-v02-zzq-single"
    dev["request"] = dev_request
    dev["allowed_inputs"][0]["binding"] = {"kind": "literal_list", "values": ["ZZQ"]}
    dev["allowed_inputs"][1]["binding"] = {"kind": "literal_list",
                                           "values": ["2025-09-01T00:00:00Z",
                                                      "2025-10-01T00:00:00Z"]}
    dev["output_needs"] = [
        {"name": "zzq_swing", "description": "Made-up ticker ZZQ swing in percent.",
         "format": "number", "nullable": True},
        {"name": "zzq_bars", "description": "Made-up count of ZZQ bars.",
         "format": "integer", "nullable": False},
    ]
    dev["source_attribution"] = "Made-up offline-control case (ticker ZZQ)."
    packs = {}
    for name, cases in (("train-pack", [zza, zzb]), ("test-pack", [dev])):
        directory = tmp_path / name
        directory.mkdir()
        for file_name, data in base.items():
            (directory / file_name).write_bytes(data)
        (directory / "cases.json").write_text(json.dumps({"cases": cases}), "utf-8")
        packs[name] = directory
    assert context.context_id
    return packs


def normal_steps(demo: dict) -> list[dict]:
    steps = []
    for step in demo["steps"]:
        steps.append({"plan": copy.deepcopy(step["plan"]), "kind": step["kind"]})
    return steps


def build_run(tmp_path: Path, packs: dict, specs: list[dict], *,
              verdict_patches: dict | None = None,
              predicates: dict | None = None) -> dict:
    pack = memory.load_pack(packs["test-pack"])
    run = tmp_path / "run"
    run.mkdir()
    plan_entries = []
    verdicts = {}
    for spec in specs:
        case = GenerationInput.model_validate(spec["case"])
        trajectory_id, seed = spec["id"], spec["seed"]
        adapter = run / "adapter" / trajectory_id
        adapter.mkdir(parents=True)
        materialized = []
        steps = spec["steps"]
        summary_steps = []
        for index, raw_step in enumerate(steps, start=1):
            plan = raw_step["plan"]
            kind = raw_step.get("kind") or ("final" if index == len(steps) else "continue")
            validation = validate_step(plan, case, step_context(pack.context, materialized),
                                       step_index=index)
            if raw_step.get("raw"):
                compiled, execution = raw_step["compiled"], raw_step["execution"]
                observed = raw_step.get("observed_rows")
            else:
                assert validation.valid, (trajectory_id, index, validation.issue_codes())
                if kind == "continue":
                    relation = validation.materialized
                    materialized.append(relation)
                    compiled = [{"op_id": f"s{index}_{relation.name}",
                                 "node_id": relation.from_node}]
                    execution = {"roots": [relation.from_node], "not_run": [],
                                 "downstream_of_text_node": []}
                    observed = raw_step.get("observed_rows", 1)
                else:
                    split = execution_plan(validation.step.nodes, validation.step.outputs)
                    compiled = [{"op_id": f"s{index}_r{n}", "node_id": node}
                                for n, node in enumerate(split["roots"], start=1)]
                    execution = dict(split)
                    observed = None
            child_rows = raw_step.get("child_rows", observed if observed is not None else 1)
            (run / "trajectories" / trajectory_id).mkdir(parents=True, exist_ok=True)
            if kind == "continue":
                leaf = f"leaf_retrieval_round_{index}_{compiled[0]['op_id']}_0"
                df = {"col": {str(n): 1 for n in range(child_rows)}}
                outputs = {f"round_{index}": {leaf: [json.dumps({"table": {"df": df}})]}}
            else:
                outputs = {f"round_{index}": {
                    f"leaf_retrieval_round_{index}_{entry['op_id']}_0":
                        [json.dumps({"table": {"df": {"z": {"0": 1}}}})]
                    for entry in compiled}}
            (run / "trajectories" / trajectory_id
             / f"child-{index}-result.json").write_text(
                json.dumps({"ok": True, "data": {"result": {"outputs": outputs}}}), "utf-8")
            attempts = []
            for attempt in raw_step.get("attempts", [{"verdict": "accepted"}]):
                candidate = attempt.get("candidate", plan)
                raw_text = attempt.get("raw_text", json.dumps(plan, ensure_ascii=False))
                attempts.append({"attempt": len(attempts) + 1,
                                 "verdict": attempt["verdict"],
                                 "model": {"raw_text": raw_text},
                                 "candidate": candidate})
            record = {"step_index": index, "kind": kind, "outcome": "emitted",
                      "observed_rows": observed, "candidate": raw_step.get("candidate", plan),
                      "attempts": attempts, "compiled": compiled, "execution": execution}
            summary_steps.append({"step_index": index, "kind": kind, "outcome": "emitted",
                                  "observed": observed is not None,
                                  "observed_rows": observed})
            (adapter / f"call-{index:03d}.json").write_text(json.dumps({
                "call": index, "trajectory_id": trajectory_id, "case_id": case.case_id,
                "seed": seed, "step": record}), "utf-8")
        (adapter / "trajectory.json").write_text(json.dumps({
            "trajectory_id": trajectory_id, "case_id": case.case_id, "seed": seed,
            "steps": summary_steps,
            "adapter_stop_reason": spec.get("stop_reason", "final")}), "utf-8")
        plan_entries.append({"id": trajectory_id, "case_id": case.case_id, "seed": seed,
                             "mode": "model"})
        verdicts[trajectory_id] = {
            "case_id": case.case_id, "seed": seed, "reached_final": True,
            "stop_reason": spec.get("stop_reason", "final"),
            "final_step": len(steps), "agrees": True, "roles": {},
        }
    (run / "run-plan.json").write_text(json.dumps({"trajectories": plan_entries}), "utf-8")
    for trajectory_id, patch in (verdict_patches or {}).items():
        verdicts[trajectory_id].update(patch)
    verdicts_path = tmp_path / "verdicts.json"
    verdicts_path.write_text(json.dumps({"version": writeback.VERDICTS_VERSION,
                                         "label": "test", "trajectories": verdicts}), "utf-8")
    donor_ids = list(memory.load_pack(packs["train-pack"]).dev_cases)
    predicate_path = tmp_path / "predicates.json"
    predicate_path.write_text(json.dumps(
        predicates if predicates is not None else {case.case_id: {} for case in donor_ids}),
        "utf-8")
    return {"run": run, "packs": packs, "verdicts": verdicts_path,
            "predicates": predicate_path, "verdict_map": verdicts}


def options(paths: dict, out: Path) -> dict:
    return dict(run=paths["run"], train_pack=paths["packs"]["train-pack"],
                test_pack=paths["packs"]["test-pack"], verdicts=paths["verdicts"],
                predicates=paths["predicates"], run_label="wb-test", out=out,
                checked_at="2026-11-30T05:00:00+08:00")


def two_seeds(tmp_path: Path, *, draft: bool = False) -> dict:
    packs = make_packs(tmp_path)
    zza_steps = normal_steps(demos()[ZZA])
    other = copy.deepcopy(zza_steps)
    other[0]["plan"]["private_scope"] = "local"
    specs = [
        {"id": "zza-s0", "case": demos()[ZZA]["case"], "seed": 0, "steps": zza_steps},
        {"id": "zza-s1", "case": demos()[ZZA]["case"], "seed": 1, "steps": other},
        {"id": "zzb-s1", "case": demos()[ZZB]["case"], "seed": 1,
         "steps": normal_steps(demos()[ZZB])},
    ]
    if draft:
        specs[0]["steps"][0]["attempts"] = [
            {"verdict": "step_invalid", "raw_text": "{\"draft\": true}",
             "candidate": {"draft": True}},
            {"verdict": "accepted"},
        ]
    return build_run(tmp_path, packs, specs)


def test_one_entry_per_request_lower_seed_and_the_accepted_plan(tmp_path: Path) -> None:
    paths = two_seeds(tmp_path, draft=True)
    result = writeback.execute(**options(paths, tmp_path / "out"))
    assert result.exit_code == 0, result.lines
    assert "WRITEBACK_DONE entries=2 requests=2 trajectories=3" in result.lines
    collection = json.loads((tmp_path / "out" / "pool-pack" / "demonstrations.json")
                            .read_text("utf-8"))
    assert [entry["demo_id"] for entry in collection["demonstrations"]] == [ZZA, ZZB]
    zza_entry = collection["demonstrations"][0]
    assert zza_entry["verification"]["source"]["trajectory_id"] == "zza-s0"
    assert zza_entry["verification"]["source"]["attempts"] == [2, 1]
    expected_plan = demos()[ZZA]["steps"][0]["plan"]
    assert [entry["plan"] for entry in zza_entry["steps"]] == [
        expected_plan, demos()[ZZA]["steps"][1]["plan"]]
    # the draft is not what was written
    assert "draft" not in json.dumps(zza_entry["steps"][0]["plan"])
    assert zza_entry["steps"][0]["plan_sha256"] == memory.plan_sha256(expected_plan)
    request_lines = [line for line in result.lines if line.startswith("WRITEBACK_REQUEST")]
    assert f"WRITEBACK_REQUEST {ZZA} zza-s0" in request_lines
    assert (tmp_path / "out" / "pool-pack" / "FREEZE.txt").exists()
    assert result.report["entries"][0]["demo_id"] == ZZA


def test_a_swapped_seed_directory_is_refused(tmp_path: Path) -> None:
    paths = two_seeds(tmp_path)
    adapter = Path(paths["run"]) / "adapter"
    temporary = tmp_path / "swap"
    (adapter / "zza-s0").rename(temporary)
    (adapter / "zza-s1").rename(adapter / "zza-s0")
    temporary.rename(adapter / "zza-s1")
    result = writeback.execute(**options(paths, tmp_path / "out"))
    refused = [line for line in result.lines if "zza-s0 REFUSED RECORD" in line]
    assert refused, result.lines


def test_swapped_call_files_of_a_step_are_refused(tmp_path: Path) -> None:
    paths = two_seeds(tmp_path)
    adapter = Path(paths["run"]) / "adapter" / "zza-s0"
    one = (adapter / "call-001.json").read_text("utf-8")
    two = (adapter / "call-002.json").read_text("utf-8")
    (adapter / "call-001.json").write_text(two, "utf-8")
    (adapter / "call-002.json").write_text(one, "utf-8")
    result = writeback.execute(**options(paths, tmp_path / "out"))
    refused = [line for line in result.lines if line.startswith("WRITEBACK zza-s0 REFUSED RECORD")]
    assert refused, result.lines


def test_swapped_verdicts_are_refused(tmp_path: Path) -> None:
    paths = two_seeds(tmp_path)
    build = options(paths, tmp_path / "out")
    # Rewrite the verdicts file with the two seeds' entries swapped.
    payload = json.loads(Path(build["verdicts"]).read_text("utf-8"))
    payload["trajectories"]["zza-s0"], payload["trajectories"]["zza-s1"] = \
        payload["trajectories"]["zza-s1"], payload["trajectories"]["zza-s0"]
    Path(build["verdicts"]).write_text(json.dumps(payload), "utf-8")
    result = writeback.execute(**build)
    assert [line for line in result.lines
            if "zza-s0 REFUSED VERDICT_MISMATCH" in line], result.lines


def test_a_candidate_that_differs_from_the_reply_is_recordoned(tmp_path: Path) -> None:
    packs = make_packs(tmp_path)
    steps = normal_steps(demos()[ZZA])
    steps[0]["candidate"] = {"other": 1}
    paths = build_run(tmp_path, packs, [
        {"id": "zza-s0", "case": demos()[ZZA]["case"], "seed": 0, "steps": steps}])
    result = writeback.execute(**options(paths, tmp_path / "out"))
    assert any(line.startswith("WRITEBACK zza-s0 REFUSED RECORD")
               and "step 1" in line for line in result.lines)


@pytest.mark.parametrize("patch,word", [
    ({"seed": 7}, "VERDICT_MISMATCH"),
    ({"final_step": 1}, "VERDICT_MISMATCH"),
    ({"agrees": False}, "TABLES"),
    ({"roles": {"x/y": "other"}}, "ROLES"),
])
def test_the_verdict_gates(tmp_path: Path, patch: dict, word: str) -> None:
    packs = make_packs(tmp_path)
    paths = build_run(tmp_path, packs, [
        {"id": "zza-s0", "case": demos()[ZZA]["case"], "seed": 0,
         "steps": normal_steps(demos()[ZZA])}], verdict_patches={"zza-s0": patch})
    result = writeback.execute(**options(paths, tmp_path / "out"))
    line = next(line for line in result.lines if line.startswith("WRITEBACK zza-s0"))
    assert f"REFUSED {word}" in line or f"REFUSED {word} " in line, line


def test_not_final(tmp_path: Path) -> None:
    packs = make_packs(tmp_path)
    paths = build_run(tmp_path, packs, [
        {"id": "zza-s0", "case": demos()[ZZA]["case"], "seed": 0,
         "steps": normal_steps(demos()[ZZA])[:1], "stop_reason": "step_invalid"}])
    result = writeback.execute(**options(paths, tmp_path / "out"))
    assert any(line.startswith("WRITEBACK zza-s0 REFUSED NOT_FINAL step_invalid")
               for line in result.lines)


def test_plan_gate(tmp_path: Path) -> None:
    packs = make_packs(tmp_path)
    paths = build_run(tmp_path, packs, [
        {"id": "zza-s0", "case": demos()[ZZA]["case"], "seed": 0, "steps": [
            {"plan": {"not": "a step"}, "kind": "final", "raw": True,
             "compiled": [{"op_id": "s1_r1", "node_id": "n1"}],
             "execution": {"roots": ["n1"], "not_run": []}}]}])
    result = writeback.execute(**options(paths, tmp_path / "out"))
    assert any(line.startswith("WRITEBACK zza-s0 REFUSED PLAN") for line in result.lines)


def test_predicates_gate(tmp_path: Path) -> None:
    packs = make_packs(tmp_path)
    paths = build_run(tmp_path, packs, [
        {"id": "zza-s0", "case": demos()[ZZA]["case"], "seed": 0,
         "steps": normal_steps(demos()[ZZA])}],
        predicates={ZZA: {"demo.fact_ohlc_10m": [["timestamp", "ge",
                                                  "2025-02-01T00:00:00Z"]]},
                    ZZB: {}})
    result = writeback.execute(**options(paths, tmp_path / "out"))
    assert any("REFUSED PREDICATES" in line for line in result.lines)


def test_leak_gate_through_a_development_literal(tmp_path: Path) -> None:
    packs = make_packs(tmp_path)
    steps = normal_steps(demos()[ZZA])
    steps[1]["plan"]["unsupported"] = ["A made-up note about ZZQ bars."]
    paths = build_run(tmp_path, packs, [
        {"id": "zza-s0", "case": demos()[ZZA]["case"], "seed": 0, "steps": steps}])
    result = writeback.execute(**options(paths, tmp_path / "out"))
    assert any("REFUSED LEAK" in line for line in result.lines), result.lines


def test_block_gate_at_step_two_only(tmp_path: Path) -> None:
    packs = make_packs(tmp_path)
    steps = normal_steps(demos()[ZZA])
    steps[1]["plan"]["unsupported"] = ["x" * 400 for _ in range(16)]
    paths = build_run(tmp_path, packs, [
        {"id": "zza-s0", "case": demos()[ZZA]["case"], "seed": 0, "steps": steps}])
    result = writeback.execute(**options(paths, tmp_path / "out"))
    line = next(line for line in result.lines if line.startswith("WRITEBACK zza-s0"))
    assert "REFUSED BLOCK 2:" in line, line
    assert not (tmp_path / "out" / "pool-pack").exists()


def test_zero_entries_exit_zero_and_no_pool_pack(tmp_path: Path) -> None:
    packs = make_packs(tmp_path)
    paths = build_run(tmp_path, packs, [
        {"id": "zza-s0", "case": demos()[ZZA]["case"], "seed": 0,
         "steps": normal_steps(demos()[ZZA])}],
        verdict_patches={"zza-s0": {"agrees": False}})
    result = writeback.execute(**options(paths, tmp_path / "out"))
    assert result.exit_code == 0
    assert "WRITEBACK_DONE entries=0 requests=2 trajectories=1" in result.lines
    assert not (tmp_path / "out" / "pool-pack").exists()
    assert (tmp_path / "out" / "gate-report.json").exists()


def test_a_build_failure_is_exit_one_with_no_pool_pack(tmp_path: Path, monkeypatch) -> None:
    packs = make_packs(tmp_path)
    paths = build_run(tmp_path, packs, [
        {"id": "zza-s0", "case": demos()[ZZA]["case"], "seed": 0,
         "steps": normal_steps(demos()[ZZA])}])

    def failing_build(*_args, **_kwargs):
        return False, {"ok": False, "reason": "COUNT 3"}, ["MEMORY_STORE_FAIL COUNT 3"]

    monkeypatch.setattr(writeback.memory, "build_store", failing_build)
    result = writeback.execute(**options(paths, tmp_path / "out"))
    assert result.exit_code == 1
    assert result.lines[0] == "WRITEBACK_FAIL BUILD COUNT 3"
    assert not (tmp_path / "out" / "pool-pack").exists()


def test_the_out_directory_must_not_exist(tmp_path: Path) -> None:
    packs = make_packs(tmp_path)
    paths = build_run(tmp_path, packs, [
        {"id": "zza-s0", "case": demos()[ZZA]["case"], "seed": 0,
         "steps": normal_steps(demos()[ZZA])}])
    (tmp_path / "out").mkdir()
    with pytest.raises(writeback.InputError):
        writeback.execute(**options(paths, tmp_path / "out"))


def test_an_unknown_case_is_an_input_error(tmp_path: Path) -> None:
    packs = make_packs(tmp_path)
    paths = build_run(tmp_path, packs, [
        {"id": "zza-s0", "case": demos()[ZZA]["case"], "seed": 0,
         "steps": normal_steps(demos()[ZZA])}])
    payload = json.loads((Path(paths["run"]) / "run-plan.json").read_text("utf-8"))
    payload["trajectories"][0]["case_id"] = "dev-v02-not-in-train"
    (Path(paths["run"]) / "run-plan.json").write_text(json.dumps(payload), "utf-8")
    with pytest.raises(writeback.InputError):
        writeback.execute(**options(paths, tmp_path / "out"))


def test_a_pack_mismatch_is_an_input_error(tmp_path: Path) -> None:
    packs = make_packs(tmp_path)
    paths = build_run(tmp_path, packs, [
        {"id": "zza-s0", "case": demos()[ZZA]["case"], "seed": 0,
         "steps": normal_steps(demos()[ZZA])}])
    binding = packs["test-pack"] / "physical-binding.json"
    binding.write_bytes(binding.read_bytes() + b" ")
    with pytest.raises(writeback.InputError):
        writeback.execute(**options(paths, tmp_path / "out"))


def test_the_summary_must_name_this_trajectory(tmp_path: Path) -> None:
    packs = make_packs(tmp_path)
    paths = build_run(tmp_path, packs, [
        {"id": "zza-s0", "case": demos()[ZZA]["case"], "seed": 0,
         "steps": normal_steps(demos()[ZZA])}])
    summary_path = Path(paths["run"]) / "adapter" / "zza-s0" / "trajectory.json"
    summary = json.loads(summary_path.read_text("utf-8"))
    summary["trajectory_id"] = "somebody-else"
    summary_path.write_text(json.dumps(summary), "utf-8")
    result = writeback.execute(**options(paths, tmp_path / "out"))
    assert any(line.startswith("WRITEBACK zza-s0 REFUSED RECORD")
               and "another trajectory" in line for line in result.lines)


def test_a_raw_reply_that_differs_from_the_candidate_is_refused(tmp_path: Path) -> None:
    packs = make_packs(tmp_path)
    steps = normal_steps(demos()[ZZA])
    steps[0]["attempts"] = [{"verdict": "accepted",
                             "raw_text": json.dumps({"other": 1})}]
    paths = build_run(tmp_path, packs, [
        {"id": "zza-s0", "case": demos()[ZZA]["case"], "seed": 0, "steps": steps}])
    result = writeback.execute(**options(paths, tmp_path / "out"))
    assert any(line.startswith("WRITEBACK zza-s0 REFUSED RECORD")
               and "reply and candidate differ" in line for line in result.lines)


def test_a_malformed_compiled_record_is_one_refusal_not_a_crash(tmp_path: Path) -> None:
    packs = make_packs(tmp_path)
    paths = build_run(tmp_path, packs, [
        {"id": "zza-s0", "case": demos()[ZZA]["case"], "seed": 0,
         "steps": normal_steps(demos()[ZZA])}])
    call_path = Path(paths["run"]) / "adapter" / "zza-s0" / "call-001.json"
    call = json.loads(call_path.read_text("utf-8"))
    call["step"]["compiled"] = [{}]
    call_path.write_text(json.dumps(call), "utf-8")
    result = writeback.execute(**options(paths, tmp_path / "out"))
    assert result.exit_code == 0
    assert any(line.startswith("WRITEBACK zza-s0 REFUSED RECORD")
               for line in result.lines)


def test_the_report_keeps_the_gates_after_the_first_failure(tmp_path: Path) -> None:
    packs = make_packs(tmp_path)
    steps = normal_steps(demos()[ZZA])
    steps[1]["plan"]["unsupported"] = ["A made-up note about ZZQ bars."]
    paths = build_run(tmp_path, packs, [
        {"id": "zza-s0", "case": demos()[ZZA]["case"], "seed": 0, "steps": steps}],
        verdict_patches={"zza-s0": {"agrees": False, "roles": {"x/y": "other"}}})
    result = writeback.execute(**options(paths, tmp_path / "out"))
    report = json.loads((tmp_path / "out" / "gate-report.json").read_text("utf-8"))
    item = report["trajectories"][0]
    assert item["verdict"] == "REFUSED" and item["reason"].startswith("TABLES")
    checks = {check["gate"]: check for check in item["checks"]}
    assert checks["TABLES"]["ok"] is False
    assert checks["ROLES"]["ok"] is False
    assert checks["PLAN"]["ok"] is True
    assert checks["PREDICATES"]["ok"] is True
    assert checks["LEAK"]["ok"] is False
    assert checks["BLOCK"]["ok"] is True


def test_a_joined_column_after_its_drop_is_not_credited(tmp_path: Path) -> None:
    plans = [{"nodes": [
        _scan("a", OHLC), _project("dropped", "a", ["symbol"]),
        _scan("b", OHLC), _join("both", "dropped", "b"),
        _filter("after", "both", [{"column": "timestamp", "op": "ge",
                                   "value": "2025-02-01T00:00:00Z"}]),
    ]}]
    listed = [(OHLC, "timestamp", "ge", "2025-02-01T00:00:00Z")]
    with pytest.raises(writeback.Refusal) as caught:
        _predicates(plans, [], listed, ["after"])
    assert "PREDICATES MISSING" in str(caught.value)


def _aggregate(node_id: str, source: str, group_by: list[str], measures: list[dict]) -> dict:
    return {"node_id": node_id, "op": "aggregate", "inputs": [source],
            "params": {"op": "aggregate", "group_by": group_by, "measures": measures}}


def _derive(node_id: str, source: str, columns: list[dict]) -> dict:
    return {"node_id": node_id, "op": "derive", "inputs": [source],
            "params": {"op": "derive", "columns": columns}}


def test_a_grouped_column_stays_alive_after_an_aggregate() -> None:
    plans = [{"nodes": [
        _scan("bars", OHLC),
        _aggregate("agg", "bars", ["symbol", "timestamp"],
                   [{"name": "n", "func": "count", "declared_type": "integer"}]),
        _filter("after", "agg", [{"column": "timestamp", "op": "ge",
                                  "value": "2025-02-01T00:00:00Z"}]),
    ]}]
    _predicates(plans, [], [(OHLC, "timestamp", "ge", "2025-02-01T00:00:00Z")], ["after"])


def test_a_measure_named_like_a_scanned_column_is_not_that_column() -> None:
    plans = [{"nodes": [
        _scan("bars", OHLC),
        _aggregate("agg", "bars", ["symbol"],
                   [{"name": "timestamp", "func": "max", "column": "timestamp",
                     "declared_type": "timestamp"}]),
        _filter("after", "agg", [{"column": "timestamp", "op": "ge",
                                  "value": "2025-02-01T00:00:00Z"}]),
    ]}]
    listed = [(OHLC, "timestamp", "ge", "2025-02-01T00:00:00Z")]
    with pytest.raises(writeback.Refusal) as caught:
        _predicates(plans, [], listed, ["after"])
    assert "PREDICATES MISSING" in str(caught.value)


def test_a_derived_column_never_becomes_alive() -> None:
    plans = [{"nodes": [
        _scan("bars", OHLC),
        _project("dropped", "bars", ["symbol", "open"]),
        _derive("again", "dropped", [{"name": "timestamp", "declared_type": "timestamp",
                                      "expr": lit("timestamp", "2025-02-01T00:00:00Z")}]),
        _filter("after", "again", [{"column": "timestamp", "op": "ge",
                                    "value": "2025-02-01T00:00:00Z"}]),
    ]}]
    listed = [(OHLC, "timestamp", "ge", "2025-02-01T00:00:00Z")]
    with pytest.raises(writeback.Refusal) as caught:
        _predicates(plans, [], listed, ["after"])
    assert "PREDICATES MISSING" in str(caught.value)


def test_an_in_list_with_duplicates_is_the_same_set() -> None:
    plans = [{"nodes": [
        _scan("bars", OHLC),
        _filter("feb", "bars", [{"column": "symbol", "op": "in",
                                 "values": ["ZZA", "ZZA"]}]),
    ]}]
    _predicates(plans, [], [(OHLC, "symbol", "in", ["ZZA"])], ["feb"])


def test_an_other_labelled_case_without_a_match_says_no_same_structure(tmp_path: Path) -> None:
    store = pool(tmp_path)
    case = other_structure_query()
    case = case.model_copy(update={"request": "zzz qqq xyz"})
    choice = choose(store, {"t1": case}, same_structure=True).choices["t1"]
    assert choice.status == "no_example"
    assert choice.reason == "NO_SAME_STRUCTURE"


def test_an_unreadable_pack_is_an_input_error(tmp_path: Path) -> None:
    packs = make_packs(tmp_path)
    paths = build_run(tmp_path, packs, [
        {"id": "zza-s0", "case": demos()[ZZA]["case"], "seed": 0,
         "steps": normal_steps(demos()[ZZA])}])
    (packs["train-pack"] / "context.json").unlink()
    with pytest.raises(writeback.InputError):
        writeback.execute(**options(paths, tmp_path / "out"))


def test_two_runs_with_checked_at_write_identical_bytes(tmp_path: Path) -> None:
    packs = make_packs(tmp_path)
    paths = build_run(tmp_path, packs, [
        {"id": "zza-s0", "case": demos()[ZZA]["case"], "seed": 0,
         "steps": normal_steps(demos()[ZZA])}])
    one = writeback.execute(**options(paths, tmp_path / "out-one"))
    two = writeback.execute(**options(paths, tmp_path / "out-two"))
    assert one.exit_code == two.exit_code == 0
    first = (tmp_path / "out-one" / "pool-pack" / "demonstrations.json").read_bytes()
    second = (tmp_path / "out-two" / "pool-pack" / "demonstrations.json").read_bytes()
    assert first == second
    assert (tmp_path / "out-one" / "gate-report.json").read_bytes() == \
        (tmp_path / "out-two" / "gate-report.json").read_bytes()
