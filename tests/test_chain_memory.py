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
