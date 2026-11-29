"""Worked examples of release chain9 (analytics_agent.chain.memory).

Every store is built in tmp_path from tests/fixtures/chain9-memory, whose two
demonstrations use the made-up tickers ZZA and ZZB.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import sqlite3
import sys
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from analytics_agent.chain import memory
from analytics_agent.chain.memory import (
    BLOCK_OVERHEAD_BYTES,
    BLOCK_PURPOSE,
    MEMORY_BLOCK_MAX_BYTES,
    Demonstration,
    MemoryChoice,
    added_bytes,
    block_for_step,
    build_store,
    demonstration_from_episode,
    leak_findings,
    open_and_choose,
    render_block,
    structure_label,
)
from analytics_agent.chain.prompt import build_chain_prompt, chain_state
from analytics_agent.chain.step import step_context
from analytics_agent.dynamic.models import GenerationInput
from analytics_agent.learning import LearningEpisode, MemoryQuery, SQLiteMemoryStore
from analytics_agent.learning.sqlite_store import tokenize

from chain_support import PACK_DIR, require_pack

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "chain9-memory"
ZZA = "demo-v01-zza-july-swing"
ZZB = "demo-v01-zzb-pair-bars"


def fixture() -> dict:
    return json.loads((FIXTURES / "demonstrations.json").read_text("utf-8"))


def write_collection(directory: Path, collection: dict) -> tuple[Path, Path]:
    directory.mkdir(parents=True, exist_ok=True)
    data = directory / "demonstrations.json"
    data.write_text(json.dumps(collection, indent=2, ensure_ascii=False) + "\n", "utf-8")
    freeze = directory / "FREEZE.txt"
    freeze.write_text(hashlib.sha256(data.read_bytes()).hexdigest() + "  demonstrations.json\n",
                      "utf-8")
    return data, freeze


def pool(tmp_path: Path, name: str = "pool") -> Path:
    require_pack()
    data, freeze = write_collection(tmp_path / f"{name}-data", fixture())
    store = tmp_path / f"{name}.sqlite"
    ok, record, lines = build_store(data, freeze, PACK_DIR, store, 2)
    assert ok, lines
    return store


def query_case(request: str) -> GenerationInput:
    """A made-up case that asks the given request (the fixture's first case)."""

    raw = copy.deepcopy(fixture()["demonstrations"][0]["case"])
    raw["case_id"] = "zz-query"
    raw["request"] = request
    return GenerationInput.model_validate(raw)


QUERY = ("For ZZA in [2025-07-01T00:00:00Z, 2025-08-01T00:00:00Z), find the highest and the "
         "lowest observed close and report the swing in percent.")


def choose(store: Path, cases: dict) -> memory.MemoryStart:
    pack = require_pack()
    return open_and_choose(store, context=pack.context, pack_cases=pack.cases,
                           pack_dir=PACK_DIR, cases_by_trajectory=cases)


def demos(store: Path) -> dict[str, Demonstration]:
    pack = require_pack()
    out = {}
    with SQLiteMemoryStore(store) as opened:
        for demo_id in (ZZA, ZZB):
            episode = opened.get_episode(demo_id, tenant_id=memory.MEMORY_TENANT,
                                         privacy_scope="privacy-v0.2:LOCAL_TRUSTED",
                                         catalog_version=pack.context.context_id)
            demo, reason = demonstration_from_episode(
                episode, pack_case_ids=set(pack.cases),
                pack_requests=[c.request for c in pack.cases.values()],
                context_hash=memory.context_sha256(PACK_DIR), query_text="-")
            assert reason is None
            out[demo_id] = demo
    return out


# -- the block -----------------------------------------------------------------------

def test_render_block(tmp_path: Path) -> None:
    first, second = demos(pool(tmp_path, "a")), demos(pool(tmp_path, "b"))
    authored = {entry["demo_id"]: entry for entry in fixture()["demonstrations"]}
    for demo_id, demo in first.items():
        n = len(demo.steps)
        for k in (1, 2, 3):
            text, shown = render_block(demo, k)
            assert (text, shown) == render_block(second[demo_id], k)  # deterministic
            assert "\n" not in text and len(f"x{text}y".splitlines()) == 1
            value = json.loads(text)
            assert list(value) == ["purpose", "request", "steps_in_example", "shown_step",
                                   "earlier_steps", "step_plan"]
            assert value["purpose"] == BLOCK_PURPOSE and len(BLOCK_PURPOSE.encode()) == 317
            assert shown == value["shown_step"] == min(k, n) and value["steps_in_example"] == n
            if shown == 1:
                assert value["earlier_steps"] == []
            else:
                step1 = authored[demo_id]["steps"][0]["materialized"]
                assert value["earlier_steps"] == [{
                    "step": 1, "table": step1["table"], "rows": step1["rows"],
                    "columns": [f"{c['name']}:{c['type']}" for c in step1["columns"]]}]
            plan = authored[demo_id]["steps"][shown - 1]["plan"]
            # The plan keeps its authored key order after the store's round trip.
            assert json.dumps(value["step_plan"]) == json.dumps(plan)
    assert render_block(first[ZZA], 2)[0] == render_block(first[ZZA], 3)[0]


def test_added_bytes_is_the_growth_of_the_user_message(tmp_path: Path) -> None:
    pack = require_pack()
    demo = demos(pool(tmp_path))[ZZA]
    case = pack.cases["chain-scripted-aapl-feb"]
    state = chain_state(1, [], 3)
    plain = build_chain_prompt(case, pack.context, state)
    for k in (1, 2):
        text, _ = render_block(demo, k)
        shown = build_chain_prompt(case, pack.context, state, worked_example=text)
        assert added_bytes(text) == len(text.encode()) + 18 == len(text.encode()) + BLOCK_OVERHEAD_BYTES
        assert len(shown[1].content.encode()) - len(plain[1].content.encode()) == added_bytes(text)


def padded(demo: Demonstration) -> Demonstration:
    return replace(demo, request=demo.request + " " + "Zorblex quintal mardow. " * 120)


def test_an_over_limit_block_is_not_used(tmp_path: Path) -> None:
    demo = padded(demos(pool(tmp_path))[ZZA])
    choice = MemoryChoice("t", "chosen", None, demo, 0.5, 5, 10, 2)
    text, record = block_for_step(choice, 1)
    assert text is None
    assert record["status"] == "over_limit" and record["reason"] == "OVER_LIMIT"
    assert record["added_bytes"] > MEMORY_BLOCK_MAX_BYTES and record["block_sha256"] is None
    assert record["episode_id"] == ZZA and record["shown_step"] == 1


def test_block_for_step_records(tmp_path: Path) -> None:
    demo = demos(pool(tmp_path))[ZZA]
    choice = MemoryChoice("t", "chosen", None, demo, 0.25, 5, 20, 2)
    text, record = block_for_step(choice, 3)
    assert record == {
        "version": "chain9-memory/v1", "status": "used", "reason": None, "episode_id": ZZA,
        "score": 0.25, "matched": 5, "union": 20, "steps_in_example": 2, "shown_step": 2,
        "block_sha256": hashlib.sha256(text.encode()).hexdigest(),
        "block_bytes": len(text.encode()), "added_bytes": len(text.encode()) + 18}
    none, record = block_for_step(MemoryChoice.missing("t"), 1)
    assert none is None and record["status"] == "no_example" and record["reason"] == "NOT_CHOSEN"
    assert all(record[k] is None for k in ("episode_id", "block_sha256", "added_bytes"))
    broken = replace(demo, steps=(replace(demo.steps[0], plan_json="{"),) + demo.steps[1:])
    none, record = block_for_step(replace(choice, demonstration=broken), 1)
    assert none is None and record["status"] == "render_failed"
    assert record["reason"] == "JSONDecodeError"


# -- start-up retrieval: the store's failures give "no example" ---------------------------

def test_a_missing_store_is_not_created(tmp_path: Path) -> None:
    path = tmp_path / "absent.sqlite"
    start = choose(path, {"t1": query_case(QUERY)})
    assert start.store_status == "missing" and start.store_reason == "STORE_MISSING"
    assert start.choices["t1"].status == "no_example"
    assert start.choices["t1"].reason == "STORE_MISSING"
    assert not path.exists()


def test_a_schema_version_1_store(tmp_path: Path) -> None:
    path = tmp_path / "legacy.sqlite"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE memory_store_metadata (key TEXT PRIMARY KEY, "
                           "value TEXT NOT NULL)")
        connection.execute("INSERT INTO memory_store_metadata(key, value) VALUES (?, ?)",
                           ("store_schema_version", "1"))
    connection.close()
    start = choose(path, {"t1": query_case(QUERY)})
    assert start.store_status == "failed"
    assert start.choices["t1"].reason == "STORE_OPEN_FAILED:MemoryStoreError"


def test_not_a_store(tmp_path: Path) -> None:
    path = tmp_path / "text.sqlite"
    path.write_text("not sqlite", "utf-8")
    start = choose(path, {"t1": query_case(QUERY)})
    assert start.choices["t1"].reason == "STORE_NOT_SQLITE"
    assert start.store_sha256_before == hashlib.sha256(b"not sqlite").hexdigest()


def test_an_empty_store(tmp_path: Path) -> None:
    path = tmp_path / "empty.sqlite"
    SQLiteMemoryStore(path).close()
    start = choose(path, {"t1": query_case(QUERY), "t2": query_case(QUERY)})
    assert start.store_status == "read" and start.episodes_in_scope == 0
    assert [c.reason for c in start.choices.values()] == ["NO_MATCH", "NO_MATCH"]
    assert start.lines()[1] == "chain-adapter memory: t1 no example (NO_MATCH)"


def test_a_store_error_while_retrieving(tmp_path: Path, monkeypatch) -> None:
    store = pool(tmp_path)

    def broken(self, query):
        raise sqlite3.OperationalError("provoked")

    monkeypatch.setattr(SQLiteMemoryStore, "retrieve", broken)
    start = choose(store, {"t1": query_case(QUERY)})
    assert start.store_status == "read"
    assert start.choices["t1"].reason == "RETRIEVE_FAILED:OperationalError"

    def wrong_score(self, query):
        items = original(self, query)
        return [replace(items[0], score=items[0].score / 2)] + items[1:]

    monkeypatch.undo()
    original = SQLiteMemoryStore.retrieve
    monkeypatch.setattr(SQLiteMemoryStore, "retrieve", wrong_score)
    start = choose(store, {"t1": query_case(QUERY)})
    assert start.choices["t1"].reason == "MEMORY_INTERNAL_ERROR:AssertionError"


def test_an_import_failure_is_no_example(tmp_path: Path, monkeypatch) -> None:
    import builtins

    real = builtins.__import__

    def refuse(name, *args, **kwargs):
        if name.startswith("analytics_agent.learning"):
            raise ImportError("provoked")
        return real(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", refuse)
    start = choose(tmp_path / "x.sqlite", {"t1": query_case(QUERY)})
    assert start.choices["t1"].reason == "MEMORY_IMPORT_FAILED:ImportError"


# -- the chain filter --------------------------------------------------------------

def mutated(base: LearningEpisode, new_id: str, change) -> LearningEpisode:
    raw = json.loads(json.dumps(base.to_dict()))
    raw["episode_id"] = new_id
    raw["attributes"]["demo_id"] = new_id
    change(raw)
    return LearningEpisode.from_dict(raw)


def _attr(key, value):
    def change(raw):
        raw["attributes"][key] = value
    return change


def _unverified(raw):
    raw["attributes"]["verification"]["verified"] = False


def _same_request(raw):
    raw["request_text"] = QUERY


def _malformed(raw):
    raw["attributes"]["steps"][0]["kind"] = "final"


@pytest.mark.parametrize("reason, change", [
    ("NOT_DEMONSTRATION", _attr("kind", "chain-run-episode")),
    ("ATTRIBUTES_VERSION", _attr("attributes_version", "chain9-demonstration/v0")),
    ("NOT_VERIFIED", _unverified),
    ("DEVELOPMENT_CASE", _attr("case_id", "dev-v02-f1-news-lite")),
    ("SAME_REQUEST", _same_request),
    ("CONTEXT_MISMATCH", _attr("context_sha256", "0" * 64)),
    ("STEPS_MALFORMED", _malformed),
])
def test_a_rejected_candidate_is_passed_over(tmp_path: Path, reason: str, change) -> None:
    store = pool(tmp_path)
    pack = require_pack()
    with SQLiteMemoryStore(store) as opened:
        base = opened.get_episode(ZZA, tenant_id=memory.MEMORY_TENANT,
                                  privacy_scope="privacy-v0.2:LOCAL_TRUSTED",
                                  catalog_version=pack.context.context_id)
        # "demo-v01-aaa..." sorts before ZZA, so with the same request it ranks first.
        opened.append_episode(mutated(base, "demo-v01-aaa-rejected", change))
    start = choose(store, {"t1": query_case(QUERY)})
    choice = start.choices["t1"]
    assert choice.ranking[0][0] == "demo-v01-aaa-rejected"
    assert choice.status == "chosen" and choice.demonstration.demo_id == ZZA
    assert choice.filtered == (("demo-v01-aaa-rejected", reason),)
    assert choice.record()["filtered"] == [{"episode_id": "demo-v01-aaa-rejected",
                                            "reason": reason}]


def test_a_dev_episode_is_never_chosen(tmp_path: Path) -> None:
    store = pool(tmp_path)
    pack = require_pack()
    with SQLiteMemoryStore(store) as opened:
        base = opened.get_episode(ZZA, tenant_id=memory.MEMORY_TENANT,
                                  privacy_scope="privacy-v0.2:LOCAL_TRUSTED",
                                  catalog_version=pack.context.context_id)

        def as_dev(raw):
            raw.update(split="dev", retrieval_eligible=False, request_text=QUERY)

        opened.append_episode(mutated(base, "demo-v01-aaa-dev", as_dev))
    choice = choose(store, {"t1": query_case(QUERY)}).choices["t1"]
    assert choice.demonstration.demo_id == ZZA
    assert "demo-v01-aaa-dev" not in [entry[0] for entry in choice.ranking]
    assert choice.score < 1.0


def test_the_store_is_read_only_and_closed(tmp_path: Path) -> None:
    store = pool(tmp_path)
    os.utime(store, (1_000_000_000, 1_000_000_000))
    before = (hashlib.sha256(store.read_bytes()).hexdigest(), store.stat().st_mtime_ns)
    first = choose(store, {"t1": query_case(QUERY)})
    second = choose(store, {"t1": query_case(QUERY)})
    after = (hashlib.sha256(store.read_bytes()).hexdigest(), store.stat().st_mtime_ns)
    assert before == after
    assert first.store_sha256_before == first.store_sha256_after == before[0]
    assert first.choices["t1"] == second.choices["t1"]
    assert first.lines()[0] == ("chain-adapter memory on: store read, 2 episodes in scope, "
                                f"store sha256 {before[0][:16]} before and after")


def test_open_and_choose_from_a_worker_thread(tmp_path: Path) -> None:
    store = pool(tmp_path)
    found = {}
    thread = threading.Thread(target=lambda: found.update(
        start=choose(store, {"t1": query_case(QUERY)})))
    thread.start()
    thread.join()
    assert found["start"].choices["t1"].demonstration.demo_id == ZZA
    # And again on this thread: no connection outlived its thread.
    assert choose(store, {"t1": query_case(QUERY)}).choices["t1"].status == "chosen"


def test_scores_are_recomputed(tmp_path: Path) -> None:
    store = pool(tmp_path)
    choice = choose(store, {"t1": query_case(QUERY)}).choices["t1"]
    with SQLiteMemoryStore(store) as opened:
        items = opened.retrieve(MemoryQuery(
            query_text=QUERY, tenant_id=memory.MEMORY_TENANT,
            privacy_scope="privacy-v0.2:LOCAL_TRUSTED", catalog_version="finance-chain-dev-v01",
            disposition="generate", limit=100))
    query = frozenset(tokenize(QUERY))
    expected = []
    for item in items[:4]:
        episode = frozenset(tokenize(item.episode.retrieval_text))
        matched, union = len(query & episode), len(query | episode)
        assert matched / union == item.score
        expected.append((item.episode.episode_id, matched, union, item.score))
    assert choice.ranking == tuple(expected)
    assert (choice.matched, choice.union) == expected[0][1:3]
    assert choice.matched / choice.union == choice.score
    assert choice.candidates == len(items) == 2


# -- leak rules and structure labels ---------------------------------------------------

def entry() -> dict:
    return copy.deepcopy(fixture()["demonstrations"][0])


def test_leak_findings() -> None:
    pack = require_pack()
    dev = [case for case_id, case in pack.cases.items() if case_id.startswith("dev-v02-")]
    assert len(dev) == 4
    for demo in fixture()["demonstrations"]:
        assert leak_findings(demo, dev, context=pack.context) == []

    e = entry()
    e["steps"][0]["plan"]["nodes"][1]["params"]["predicates"][0]["values"] = ["AAPL"]
    assert leak_findings(e, dev, context=pack.context) == ["L1:plan:s1:AAPL"]
    e = entry()
    e["steps"][0]["plan"]["nodes"][0]["node_id"] = "nvda_bars"
    assert "L1:plan:s1:NVDA" in leak_findings(e, dev, context=pack.context)

    e = entry()
    e["steps"][0]["plan"]["nodes"][1]["params"]["predicates"][1]["value"] = "2025-03-01T00:00:00Z"
    assert leak_findings(e, dev, context=pack.context) == ["L2:plan:s1:2025-03-01T00:00:00Z", "L2:plan:s1:2025-03-01"]
    e = entry()
    e["case"]["output_needs"][0]["description"] = "the swing after 2024-11-20 noon"
    assert leak_findings(e, dev, context=pack.context) == ["L2:output_needs:2024-11-20"]

    e = entry()
    e["steps"][1]["plan"]["nodes"][0]["node_id"] = "dev-v02-scan"
    assert leak_findings(e, dev, context=pack.context) == ["L3:plan:s2:dev-v02-"]
    e = entry()
    e["verification"]["checker"]["agent"] = "copied from f2-single-aapl"
    assert "L3:verification:f2-single-aapl" in leak_findings(e, dev, context=pack.context)

    e = entry()
    words = dev[0].request.split()
    e["case"]["request"] = "For ZZA, " + " ".join(words[5:17]) + " zz."
    found = leak_findings(e, dev, context=pack.context)
    assert f"L5:request:{dev[0].case_id}" in found and all(c.startswith("L5:") for c in found)
    e = entry()
    e["case"]["request"] = "For ZZA, " + " ".join(words[5:16]) + " zz."  # 11 tokens pass
    assert leak_findings(e, dev, context=pack.context) == []

    names = memory.development_column_names(dev, context=pack.context)
    for name in ("return_percent", "first_open", "last_close", "total_volume"):
        assert name in names
        e = entry()
        e["steps"][1]["plan"]["nodes"][1]["params"]["columns"][0]["name"] = name
        assert leak_findings(e, dev, context=pack.context) == [f"L6:plan:s2:{name}"]
    e = entry()
    e["steps"][0]["plan"]["nodes"][2]["params"]["measures"][0]["name"] = "Last_Close"
    assert leak_findings(e, dev, context=pack.context) == ["L6:plan:s1:Last_Close"]
    e = entry()  # a plan output (and its need) named after a development column
    e["case"]["output_needs"][0]["name"] = "return_percent"
    e["steps"][1]["plan"]["outputs"][0]["name"] = "return_percent"
    assert leak_findings(e, dev, context=pack.context) == ["L6:plan:s2:return_percent"]

    e = entry()  # exempt: integers 0..100 and Q1..Q4
    e["case"]["request"] += " Use 0, 1, 5, 100 and Q1 to Q4."
    e["steps"][1]["plan"]["nodes"][1]["params"]["columns"][0]["expr"]["operands"][0]["value"] = 100
    assert leak_findings(e, dev, context=pack.context) == []


# Leak rule L6 on the real pack (DESIGN.md I.14 B, F-002): the ten identifier-like
# names and the fourteen column names of the schema that a development request
# or the description of one of its output needs holds as a token.
L6_IDENTIFIER_NAMES = {
    "first_open", "first_timestamp", "last_close", "last_timestamp", "netincome",
    "nvda_minus_aapl_pp", "publisheddate", "reportedcurrency", "return_percent",
    "total_volume"}
L6_SCHEMA_NAMES = {
    "close", "date", "headline", "id", "open", "period", "revenue", "summary", "symbol",
    "text", "timestamp", "title", "url", "volume"}


def test_development_column_names_on_the_real_pack() -> None:
    pack = require_pack()
    dev = [case for case_id, case in pack.cases.items() if case_id.startswith("dev-v02-")]
    schema = sorted({column.name for table in pack.context.tables for column in table.columns})
    assert schema == [
        "close", "date", "freeCashFlow", "headline", "id", "netIncome", "open", "period",
        "publishedDate", "reportedCurrency", "revenue", "summary", "symbol", "text",
        "timestamp", "title", "url", "volume"]
    names = memory.development_column_names(dev, context=pack.context)
    assert names == L6_IDENTIFIER_NAMES | L6_SCHEMA_NAMES
    assert len(names) == 24 and "freecashflow" not in names
    # An output need's name is not added on its own ("selection", "snapshot",
    # "sources" are names of output needs of the development cases).
    assert {"selection", "snapshot", "sources"} & names == set()


def test_leak_rule_l6_schema_column_names() -> None:
    pack = require_pack()
    dev = [case for case_id, case in pack.cases.items() if case_id.startswith("dev-v02-")]
    for demo in fixture()["demonstrations"]:  # the fixture creates none of the names
        assert leak_findings(demo, dev, context=pack.context) == []

    e = entry()  # a derived column named revenue
    e["steps"][1]["plan"]["nodes"][1]["params"]["columns"][0]["name"] = "revenue"
    assert leak_findings(e, dev, context=pack.context) == ["L6:plan:s2:revenue"]
    e = entry()  # an aggregate measure named revenue
    e["steps"][0]["plan"]["nodes"][2]["params"]["measures"][0]["name"] = "revenue"
    assert leak_findings(e, dev, context=pack.context) == ["L6:plan:s1:revenue"]
    e = entry()  # a plan output named revenue
    e["steps"][1]["plan"]["outputs"][0]["name"] = "revenue"
    assert leak_findings(e, dev, context=pack.context) == ["L6:plan:s2:revenue"]
    e = entry()  # compared without case: Summary
    e["steps"][1]["plan"]["outputs"][0]["name"] = "Summary"
    assert leak_findings(e, dev, context=pack.context) == ["L6:plan:s2:Summary"]
    e = entry()
    e["steps"][1]["plan"]["nodes"][1]["params"]["columns"][0]["name"] = "Summary"
    assert leak_findings(e, dev, context=pack.context) == ["L6:plan:s2:Summary"]
    for name in sorted(L6_SCHEMA_NAMES):
        e = entry()
        e["steps"][1]["plan"]["nodes"][1]["params"]["columns"][0]["name"] = name
        assert leak_findings(e, dev, context=pack.context) == [f"L6:plan:s2:{name}"]
    e = entry()  # a schema column that no development text names stays allowed
    e["steps"][1]["plan"]["nodes"][1]["params"]["columns"][0]["name"] = "freeCashFlow"
    assert leak_findings(e, dev, context=pack.context) == []


def test_build_store_refuses_a_schema_column_name(tmp_path: Path) -> None:
    """The pool build hands the pack's context to leak rule L6: the first
    demonstration with its step-2 column and output swing_pct (and the need of
    that name) renamed to revenue is valid in every other respect, and only L6
    refuses it."""

    require_pack()
    collection = fixture()
    renamed = json.loads(json.dumps(collection["demonstrations"][0])
                         .replace('"swing_pct"', '"revenue"'))
    for step in renamed["steps"]:
        step["plan_sha256"] = memory.plan_sha256(step["plan"])
    collection["demonstrations"][0] = renamed
    data, freeze = write_collection(tmp_path / "data", collection)
    store = tmp_path / "pool.sqlite"
    ok, record, lines = build_store(data, freeze, PACK_DIR, store, 2)
    assert not ok and record["reason"] == f"LEAK {ZZA} L6:plan:s2:revenue"
    assert f"MEMORY_STORE_FAIL LEAK {ZZA} L6:plan:s2:revenue" in lines
    assert not store.exists()


def test_build_store_still_passes_the_fixture(tmp_path: Path) -> None:
    require_pack()
    data, freeze = write_collection(tmp_path / "data", fixture())
    store = tmp_path / "pool.sqlite"
    ok, record, lines = build_store(data, freeze, PACK_DIR, store, 2)
    assert ok, lines
    assert record["ok"] is True and record["demos"] == 2 and store.exists()


def test_line_break_findings() -> None:
    e = entry()
    assert memory.line_break_findings(e) == []
    e["case"]["request"] += " "
    e["steps"][0]["materialized"]["table"] = "chain.s1_july\x85swing"
    e["steps"][1]["plan"]["nodes"][0]["params"]["table"] = "chain.s1\tjuly"
    assert memory.line_break_findings(e) == [
        "request:U+2029", "materialized:s1:U+0085", "plan:s2:U+0009"]


def test_structure_labels_of_the_development_cases() -> None:
    pack = require_pack()
    labels = {case_id: structure_label(case) for case_id, case in pack.cases.items()}
    assert labels == {
        "dev-v02-f2-single-aapl": "bars-one-symbol",
        "dev-v02-f2-pair-aapl-nvda": "bars-two-symbols",
        "dev-v02-f1-news-lite": "news",
        "dev-v02-f3-income-news-lite": "statement-news",
        "chain-scripted-aapl-feb": "statement-news",
    }
    assert [d["structure"] for d in fixture()["demonstrations"]] == [
        "bars-one-symbol", "bars-two-symbols"]


def test_importing_the_module_loads_no_store() -> None:
    import subprocess
    import sys

    code = ("import sys; import analytics_agent.chain.memory; "
            "print(sorted(m for m in ('analytics_agent.learning', 'sqlite3') if m in sys.modules))")
    from chain_support import REPO

    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True,
                         env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1",
                              "PYTHONPATH": str(REPO / "src")})
    assert out.stdout.strip() == "[]"


# -- the ranking process (release chain9, line L) -------------------------------------

FAKE_RANKER = FIXTURES / "fake-ranker.py"


def ranker(workdir: Path, name: str = "fake", **options: str) -> memory.RankerSpec:
    return memory.RankerSpec(name, sys.executable, str(FAKE_RANKER),
                             {key: str(value) for key, value in options.items()}, str(workdir))


def choose_ranked(store: Path, cases: dict, spec: memory.RankerSpec) -> memory.MemoryStart:
    pack = require_pack()
    return open_and_choose(store, context=pack.context, pack_cases=pack.cases,
                           pack_dir=PACK_DIR, cases_by_trajectory=cases, ranker=spec)


def test_the_order_of_the_ranking_decides_the_example(tmp_path: Path) -> None:
    store = pool(tmp_path)
    # The store's own ranking chooses ZZA for QUERY; the fake ranks ZZB first.
    assert choose(store, {"t1": query_case(QUERY)}).choices["t1"].demonstration.demo_id == ZZA
    spec = ranker(tmp_path / "by-order", scores="demo-v01-zzb-pair-bars:2.0")
    start = choose_ranked(store, {"t1": query_case(QUERY)}, spec)
    choice = start.choices["t1"]
    assert choice.status == "chosen" and choice.demonstration.demo_id == ZZB
    assert choice.score == 2.0
    assert (choice.matched, choice.union) == (None, None)
    assert choice.candidates == 2
    assert [entry[0] for entry in choice.ranking] == [ZZB, ZZA]
    assert [entry[2] for entry in choice.ranking] == [None, None]
    assert start.ranker["name"] == "fake"


def test_a_tie_is_decided_by_the_episode_id(tmp_path: Path) -> None:
    store = pool(tmp_path)
    spec = ranker(tmp_path / "tie", scores="demo-v01-zza-july-swing:1.0,"
                                          "demo-v01-zzb-pair-bars:1.0")
    choice = choose_ranked(store, {"t1": query_case(QUERY)}, spec).choices["t1"]
    assert choice.demonstration.demo_id == ZZA
    assert [entry[0] for entry in choice.ranking] == [ZZA, ZZB]


def test_null_entries_are_dropped_and_all_null_is_no_match(tmp_path: Path) -> None:
    store = pool(tmp_path)
    spec = ranker(tmp_path / "null", scores="demo-v01-zza-july-swing:2.0",
                  null="demo-v01-zza-july-swing")
    choice = choose_ranked(store, {"t1": query_case(QUERY)}, spec).choices["t1"]
    assert choice.status == "chosen" and choice.demonstration.demo_id == ZZB
    assert choice.candidates == 1 and [entry[0] for entry in choice.ranking] == [ZZB]
    spec = ranker(tmp_path / "all-null",
                  null="demo-v01-zza-july-swing,demo-v01-zzb-pair-bars")
    choice = choose_ranked(store, {"t1": query_case(QUERY)}, spec).choices["t1"]
    assert choice.status == "no_example" and choice.reason == "NO_MATCH"
    assert choice.ranking == () and choice.candidates == 0


FAILURES = [
    ({"mode": "exit3"}, "EXIT_3"),
    ({"mode": "not-json"}, "NOT_JSON"),
    ({"mode": "huge"}, "OUTPUT_TOO_LARGE"),
    ({"mode": "missing-id"}, "ITEM_IDS"),
    ({"mode": "duplicate-id"}, "ITEM_IDS"),
    ({"mode": "nan"}, "BAD_SCORE"),
    ({"mode": "bad-score"}, "BAD_SCORE"),
    ({"mode": "wrong-version"}, "BAD_VERSION"),
    ({"mode": "wrong-query-id"}, "QUERY_IDS"),
    ({"mode": "bad-shape"}, "BAD_SHAPE"),
    ({"mode": "bad-backend"}, "BAD_BACKEND"),
    ({"mode": "big-score"}, "BAD_SCORE"),
    ({"mode": "surrogate-backend"}, "BAD_BACKEND"),
    ({"mode": "detail-null"}, "BAD_SHAPE"),
]


@pytest.mark.parametrize("options, reason", FAILURES,
                         ids=[reason.lower() + "-" + str(n) for n, (_o, reason)
                              in enumerate(FAILURES)])
def test_each_failure_reason_gives_ranker_failed(tmp_path: Path, options: dict,
                                                  reason: str) -> None:
    store = pool(tmp_path)
    spec = ranker(tmp_path / "failure", **options)
    start = choose_ranked(store, {"t1": query_case(QUERY), "t2": query_case(QUERY)}, spec)
    assert start.store_status == "read"
    for tid in ("t1", "t2"):
        choice = start.choices[tid]
        assert choice.status == "no_example"
        assert choice.reason == f"RANKER_FAILED:{reason}"
        assert choice.ranking == ()
    (call,) = start.ranker["calls"]
    assert call["status"] == "failed" and call["reason"] == reason
    assert call["backend"] is None and isinstance(call["seconds"], float)
    assert (tmp_path / "failure" / "ranker-1.stderr").is_file()


def test_the_store_ranking_is_never_used_when_the_ranker_fails(tmp_path: Path) -> None:
    store = pool(tmp_path)
    # On the store's own path this request chooses ZZA; a failing fake must
    # leave both trajectories without an example, not fall back.
    assert choose(store, {"t1": query_case(QUERY)}).choices["t1"].demonstration.demo_id == ZZA
    spec = ranker(tmp_path / "no-fallback", mode="exit3")
    start = choose_ranked(store, {"t1": query_case(QUERY)}, spec)
    assert start.choices["t1"].reason == "RANKER_FAILED:EXIT_3"
    assert "RANK_FAILED" in (tmp_path / "no-fallback" / "ranker-1.stderr").read_text("utf-8")


def test_a_timeout_is_ranker_failed(tmp_path: Path, monkeypatch) -> None:
    store = pool(tmp_path)
    monkeypatch.setattr(memory, "RANKER_TIMEOUT_SECONDS", 0.5)
    spec = ranker(tmp_path / "slow", mode="sleep", sleep="2")
    start = choose_ranked(store, {"t1": query_case(QUERY)}, spec)
    assert start.choices["t1"].reason == "RANKER_FAILED:TIMEOUT"
    (call,) = start.ranker["calls"]
    assert call["status"] == "failed" and call["reason"] == "TIMEOUT"


def test_a_missing_interpreter_is_spawn(tmp_path: Path) -> None:
    store = pool(tmp_path)
    pack = require_pack()
    spec = memory.RankerSpec("fake", str(tmp_path / "no-python"), str(FAKE_RANKER), {},
                             str(tmp_path / "spawn"))
    start = open_and_choose(store, context=pack.context, pack_cases=pack.cases,
                            pack_dir=PACK_DIR,
                            cases_by_trajectory={"t1": query_case(QUERY)}, ranker=spec)
    assert start.choices["t1"].reason == "RANKER_FAILED:SPAWN"


def test_chatter_on_standard_error_does_not_change_the_answer(tmp_path: Path) -> None:
    store = pool(tmp_path)
    spec = ranker(tmp_path / "chat", mode="chatter", scores="demo-v01-zzb-pair-bars:2.0")
    start = choose_ranked(store, {"t1": query_case(QUERY)}, spec)
    assert start.choices["t1"].demonstration.demo_id == ZZB
    assert "chatter from the fake ranker" in (
        tmp_path / "chat" / "ranker-1.stderr").read_text("utf-8")


def test_the_ranking_process_gets_exactly_the_environment_of_4_4(tmp_path: Path,
                                                                 monkeypatch) -> None:
    monkeypatch.setenv("CHAIN9_RANKER_PROBE", "must not reach the ranker")
    store = pool(tmp_path)
    spec = ranker(tmp_path / "env", env="1")
    start = choose_ranked(store, {"t1": query_case(QUERY)}, spec)
    (call,) = start.ranker["calls"]
    seen = set(call["backend"]["env"].split())
    assert "CHAIN9_RANKER_PROBE" not in seen
    assert {"PATH", "HOME", "TMPDIR", "LANG", "HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE",
            "HTTP_PROXY", "https_proxy", "NO_PROXY", "OMP_NUM_THREADS"} <= seen
    assert call["seconds"] > 0.0


def test_the_records_of_a_ranker_call(tmp_path: Path) -> None:
    store = pool(tmp_path)
    spec = ranker(tmp_path / "records", detail="1",
                  scores="demo-v01-zzb-pair-bars:2.0,demo-v01-zza-july-swing:1.0")
    start = choose_ranked(store, {"t1": query_case(QUERY)}, spec)
    record = start.record()
    ranker_record = record["ranker"]
    assert set(ranker_record) == {"name", "protocol", "python", "script", "script_sha256",
                                  "options", "calls"}
    assert ranker_record["name"] == "fake"
    assert ranker_record["protocol"] == "chain9-rank/v1"
    assert ranker_record["python"] == sys.executable
    assert ranker_record["script"] == str(FAKE_RANKER)
    assert ranker_record["script_sha256"] == hashlib.sha256(FAKE_RANKER.read_bytes()).hexdigest()
    assert ranker_record["options"] == {
        "detail": "1",
        "scores": "demo-v01-zzb-pair-bars:2.0,demo-v01-zza-july-swing:1.0"}
    (call,) = ranker_record["calls"]
    assert set(call) == {"scope", "status", "reason", "seconds", "items", "queries", "backend"}
    assert (call["status"], call["reason"], call["items"], call["queries"]) == (
        "ok", None, 2, 1)
    assert call["scope"] == "privacy-v0.2:LOCAL_TRUSTED"
    assert call["backend"]["name"] == "fake"
    choice = start.choices["t1"]
    assert (choice.matched, choice.union) == (None, None)
    entry = choice.record()["ranking"][0]
    assert entry == {"episode_id": ZZB, "matched": None, "union": None, "score": 2.0,
                     "detail": {"semantic": 2.0, "bm25": 1.0}}
    lines = start.lines()
    assert lines[1].startswith("chain-adapter memory: ranker fake ok, 2 items, 1 queries, ")
    assert lines[2] == (f"chain-adapter memory: t1 example {ZZB} (score 2.000000 by fake, "
                        "2 candidates, 0 filtered)")


def test_a_start_without_a_ranker_keeps_its_record_and_its_lines(tmp_path: Path) -> None:
    store = pool(tmp_path)
    start = choose(store, {"t1": query_case(QUERY)})
    assert "ranker" not in start.record()
    assert [line for line in start.lines() if "ranker" in line] == []
    record_dir = tmp_path / "records"
    record_dir.mkdir(mode=0o700)
    memory.write_memory_start(record_dir, start)
    written = json.loads((record_dir / "memory.json").read_text("utf-8"))
    assert "ranker" not in written


def test_eligible_episodes_match_the_store_retrieve_candidates(tmp_path: Path) -> None:
    store = pool(tmp_path)
    pack = require_pack()
    with SQLiteMemoryStore(store) as opened:
        base = opened.get_episode(ZZA, tenant_id=memory.MEMORY_TENANT,
                                  privacy_scope="privacy-v0.2:LOCAL_TRUSTED",
                                  catalog_version=pack.context.context_id)

        def not_eligible(raw):
            raw.update(retrieval_eligible=False)

        def other_catalog(raw):
            raw.update(catalog_version="another-catalog")

        opened.append_episode(mutated(base, "demo-v01-aaa-ineligible", not_eligible))
        opened.append_episode(mutated(base, "demo-v01-aab-other-catalog", other_catalog))
    eligible = memory.eligible_episodes(store, context=pack.context,
                                        scope="privacy-v0.2:LOCAL_TRUSTED")
    ids = [episode.episode_id for episode in eligible]
    assert ids == [ZZA, ZZB]
    query_text = " ".join(episode.retrieval_text for episode in eligible)
    with SQLiteMemoryStore(store) as opened:
        retrieved = opened.retrieve(MemoryQuery(
            query_text=query_text, tenant_id=memory.MEMORY_TENANT,
            privacy_scope="privacy-v0.2:LOCAL_TRUSTED", catalog_version=pack.context.context_id,
            disposition="generate", limit=100))
    assert {item.episode.episode_id for item in retrieved} == set(ids)


def test_build_store_with_a_ranker(tmp_path: Path) -> None:
    require_pack()
    data, freeze = write_collection(tmp_path / "data", fixture())
    store = tmp_path / "pool.sqlite"
    spec = ranker(tmp_path / "pool-ranker",
                  scores="demo-v01-zza-july-swing:demo-v01-zza-july-swing:1.0,"
                         "demo-v01-zzb-pair-bars:demo-v01-zzb-pair-bars:1.0")
    ok, record, lines = build_store(data, freeze, PACK_DIR, store, 2, spec)
    assert ok, lines
    ranker_record = record["ranker"]
    (call,) = ranker_record["calls"]
    assert call["status"] == "ok" and call["items"] == 2 and call["queries"] == 6
    assert (call["reason"], call["backend"]["name"]) == (None, "fake")
    assert record["self_retrieval"] == {ZZA: 1, ZZB: 1}
    assert all(value["matched"] is None and value["union"] is None
               for value in record["dev_queries"].values())
    assert [line for line in lines if line.startswith("MEMORY_STORE_SELF ")] == [
        f"MEMORY_STORE_SELF {ZZA} rank=1 score=1.000",
        f"MEMORY_STORE_SELF {ZZB} rank=1 score=1.000"]
    assert store.exists()


def test_build_store_without_a_ranker_has_no_ranker_key(tmp_path: Path) -> None:
    require_pack()
    data, freeze = write_collection(tmp_path / "data", fixture())
    store = tmp_path / "pool.sqlite"
    ok, record, lines = build_store(data, freeze, PACK_DIR, store, 2)
    assert ok, lines
    assert "ranker" not in record


def test_build_store_with_a_ranker_that_does_not_rank_itself_first(tmp_path: Path) -> None:
    require_pack()
    data, freeze = write_collection(tmp_path / "data", fixture())
    spec = ranker(tmp_path / "self", scores="demo-v01-zzb-pair-bars:2.0")
    ok, record, lines = build_store(data, freeze, PACK_DIR, tmp_path / "pool.sqlite", 2, spec)
    assert not ok and record["ok"] is False
    assert record["reason"].startswith("SELF_RETRIEVAL")
    assert "MEMORY_STORE_FAIL SELF_RETRIEVAL" in lines[-1]
    assert not (tmp_path / "pool.sqlite").exists()


def test_build_store_with_a_failing_ranker(tmp_path: Path) -> None:
    require_pack()
    data, freeze = write_collection(tmp_path / "data", fixture())
    spec = ranker(tmp_path / "fail", mode="exit3")
    ok, record, lines = build_store(data, freeze, PACK_DIR, tmp_path / "pool.sqlite", 2, spec)
    assert not ok and record["ok"] is False
    assert record["reason"] == "RANKER_FAILED:EXIT_3"
    assert lines[-1] == "MEMORY_STORE_FAIL RANKER_FAILED:EXIT_3"
    assert record["ranker"]["calls"][0]["status"] == "failed"
    assert not (tmp_path / "pool.sqlite").exists()


def test_a_score_keeps_its_exact_value(tmp_path: Path) -> None:
    """Two integers one apart beside 2**53: a float conversion would tie them."""

    store = pool(tmp_path)
    spec = ranker(tmp_path / "exact",
                  scores="demo-v01-zza-july-swing:9007199254740992,"
                         "demo-v01-zzb-pair-bars:9007199254740993")
    choice = choose_ranked(store, {"t1": query_case(QUERY)}, spec).choices["t1"]
    assert choice.demonstration.demo_id == ZZB
    assert choice.score == 9007199254740993
    assert choice.record()["ranking"][0]["score"] == 9007199254740993


def test_detail_survives_when_no_candidate_is_a_demonstration(tmp_path: Path) -> None:
    pool_store = pool(tmp_path)
    pack = require_pack()
    store = tmp_path / "no-demos.sqlite"
    with SQLiteMemoryStore(pool_store) as source, SQLiteMemoryStore(store) as target:
        base = source.get_episode(ZZA, tenant_id=memory.MEMORY_TENANT,
                                  privacy_scope="privacy-v0.2:LOCAL_TRUSTED",
                                  catalog_version=pack.context.context_id)
        target.append_episode(mutated(base, "ep-1", _attr("kind", "chain-run-episode")))
        target.append_episode(mutated(base, "ep-2", _attr("kind", "chain-run-episode")))
    spec = ranker(tmp_path / "detail", detail="1")
    choice = choose_ranked(store, {"t1": query_case(QUERY)}, spec).choices["t1"]
    assert choice.status == "no_example" and choice.reason == "NO_DEMONSTRATION"
    record = choice.record()
    assert [entry["episode_id"] for entry in record["ranking"]] == ["ep-1", "ep-2"]
    assert all("detail" in entry for entry in record["ranking"])


def test_relative_ranker_paths_are_resolved_from_the_caller(tmp_path: Path,
                                                             monkeypatch) -> None:
    store = pool(tmp_path)
    monkeypatch.chdir(tmp_path)
    spec = memory.RankerSpec("fake", sys.executable, os.path.relpath(FAKE_RANKER, tmp_path),
                             {}, "rank-work")
    choice = choose_ranked(store, {"t1": query_case(QUERY)}, spec).choices["t1"]
    assert choice.status == "chosen"
    assert (tmp_path / "rank-work" / "ranker-1.stderr").is_file()
    assert (tmp_path / "rank-work" / "tmp").is_dir()


def test_the_stderr_index_counts_the_calls_of_this_start(tmp_path: Path) -> None:
    store = pool(tmp_path)
    spec = ranker(tmp_path / "restart", mode="chatter")
    cases = {"t1": query_case(QUERY)}
    first = choose_ranked(store, cases, spec)
    assert first.ranker["calls"][0]["status"] == "ok"
    assert (tmp_path / "restart" / "ranker-1.stderr").is_file()
    assert not (tmp_path / "restart" / "ranker-2.stderr").exists()
    second = choose_ranked(store, cases, spec)  # a new start in the same workdir
    assert second.ranker["calls"][0]["status"] == "ok"
    assert (tmp_path / "restart" / "ranker-1.stderr").is_file()
    assert not (tmp_path / "restart" / "ranker-2.stderr").exists()


def test_run_ranker_takes_the_call_number(tmp_path: Path) -> None:
    spec = ranker(tmp_path / "numbered")
    answer, reason, _seconds = memory.run_ranker(
        spec, [("ep-1", "alpha")], [("q1", "alpha")], number=2)
    assert reason is None and answer is not None
    assert (tmp_path / "numbered" / "ranker-2.stderr").is_file()
