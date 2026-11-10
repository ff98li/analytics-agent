"""Chain prompt and chain pack (release chain1)."""

from __future__ import annotations

import json

import pytest

from analytics_agent.chain.prompt import (
    CHAIN_SYSTEM_INSTRUCTION,
    EXECUTION_SEMANTICS,
    OUTPUT_CONTRACT_HINT,
    build_chain_prompt,
    chain_state,
    messages_sha256,
)
from analytics_agent.chain.adapter import MAX_PROMPT_BYTES
from analytics_agent.chain.step import STEP_BUDGET, Materialized, step_context, validate_step

from chain_support import PACK_DIR, V04_DIR, require_pack, scripted_steps

UNCONDITIONAL = (
    "Bind every declared output need",
    "requires non-empty nodes and outputs",
    "Every required output name binds exactly once",
    "; every outputs[].name must be a required output name",
)


def test_system_text_is_the_chain_contract() -> None:
    assert "dynamic-chain-step/v1" in CHAIN_SYSTEM_INSTRUCTION
    assert "dynamic-plan/v1" not in CHAIN_SYSTEM_INSTRUCTION
    assert 'continuation "final"' in CHAIN_SYSTEM_INSTRUCTION
    for sentence in UNCONDITIONAL:
        assert sentence not in CHAIN_SYSTEM_INSTRUCTION
        assert sentence not in OUTPUT_CONTRACT_HINT


def test_no_step_prompt_carries_an_unconditional_output_rule() -> None:
    pack = require_pack()
    for case in pack.cases.values():
        messages = build_chain_prompt(case, pack.context, chain_state(1, []))
        text = "\n".join(m.content for m in messages)
        for sentence in UNCONDITIONAL:
            assert sentence not in text, (case.case_id, sentence)
        assert "'schema_version': 'dynamic-chain-step/v1'" in text
        assert EXECUTION_SEMANTICS[0] in text
        assert text.rstrip("}\n").endswith(case.request)


def test_the_six_rewritten_notes() -> None:
    pack = require_pack()
    notes = pack.context.notes
    assert notes[0].startswith("Visible planning contract chain-v0.1.")
    assert "In the final step every required output name binds exactly once" in notes[1]
    assert "materialize[].from in a continue step" in notes[1]
    assert "in the final step bind top-level outputs" in notes[6]
    assert "A continue step has empty outputs." in notes[6]
    assert "every required output must be bound" not in notes[9]
    assert notes[9].count("Budgets: at most 64 nodes") == 1
    assert "chain.* tables are this trajectory's own intermediate results" in notes[14]
    assert "Final step, required output bound to a summarize field:" in notes[15]
    assert all(len(note) <= 1000 for note in notes) and len(notes) == 16
    source = V04_DIR / "contexts" / "finance-synthetic-coverage-v04.json"
    if not source.exists():
        pytest.skip(f"v0.4 pack not found at {V04_DIR}")
    original = json.loads(source.read_text("utf-8"))
    changed = [index + 1 for index, (old, new) in enumerate(zip(original["notes"], notes))
               if old != new]
    assert changed == [1, 2, 7, 10, 15, 16]
    assert [t.model_dump(mode="python") for t in pack.context.tables] == original["tables"]


def test_the_four_cases_are_the_v04_cases() -> None:
    pack = require_pack()
    source = V04_DIR / "generation-inputs.json"
    if not source.exists():
        pytest.skip(f"v0.4 pack not found at {V04_DIR}")
    original = json.loads(source.read_text("utf-8"))["cases"]
    ours = json.loads((PACK_DIR / "cases.json").read_text("utf-8"))["cases"]
    assert len(ours) == 4
    for old, new in zip(original, ours):
        assert new["context_ref"] == pack.context.context_id
        assert {**new, "context_ref": old["context_ref"]} == old


def test_prompt_is_deterministic_and_bounded() -> None:
    """A third-step prompt with two materialized relations and full observations.

    The adapter refuses a prompt over MAX_PROMPT_BYTES instead of sending it
    (tests/test_chain_adapter.py); here the ordinary case stays well under it.
    Lumilake caps the preview at 900 characters and adds one statistics line
    per numeric column.
    """

    pack = require_pack()
    case = pack.cases["chain-scripted-aapl-feb"]
    first, _second = scripted_steps()
    one = validate_step(first, case, pack.context, step_index=1)
    two = Materialized(2, "again", "m", list(one.materialized.columns))
    context = step_context(pack.context, [one.materialized, two])
    stats = "".join(f"{c.name}: n=1 sum=1.235e+09 min=1.235e+09 max=1.235e+09 avg=1.235e+09\n"
                    for c in one.materialized.columns if c.type in ("integer", "number"))
    observation = "rows=1\n" + stats + "preview=" + "x" * 900 + "..."
    prior = [{"step": 1, "table": one.materialized.table, "from_node": "ret",
              "observation": observation},
             {"step": 2, "table": two.table, "from_node": "m", "observation": observation}]
    for each in pack.cases.values():
        start = build_chain_prompt(each, pack.context, chain_state(1, []))
        again = build_chain_prompt(each, pack.context, chain_state(1, []))
        assert messages_sha256(start) == messages_sha256(again)
        last = build_chain_prompt(each, context, chain_state(3, prior))
        size = sum(len(m.content.encode("utf-8")) for m in last)
        assert "chain.s2_again" in last[1].content
        assert size <= MAX_PROMPT_BYTES - 4096, (each.case_id, size)


def test_chain_state_and_chain_tables_reach_the_prompt() -> None:
    pack = require_pack()
    case = pack.cases["chain-scripted-aapl-feb"]
    first, _second = scripted_steps()
    one = validate_step(first, case, pack.context, step_index=1)
    observation = 'rows=1\nbars: n=1 sum=1794 min=1794 max=1794 avg=1794\npreview=[{"symbol": "AAPL"}]'
    state = chain_state(2, [{"step": 1, "table": one.materialized.table,
                            "from_node": one.materialized.from_node,
                            "observation": observation}])
    assert state["step_index"] == 2 and state["steps_after_this_one"] == STEP_BUDGET - 2
    assert state["must_be_final"] is False
    assert chain_state(STEP_BUDGET, [])["must_be_final"] is True
    messages = build_chain_prompt(case, step_context(pack.context, [one.materialized]), state)
    user = messages[1].content
    assert "'chain.s1_feb_ohlc': {'columns': {'symbol': 'text NOT NULL'" in user
    assert repr(observation) in user
    assert "intermediate result computed by step 1 on the executor's data" in user
