"""Chain prompt and chain pack (release chain1; prompt v2 of release chain2)."""

from __future__ import annotations

import json

import pytest

from analytics_agent.chain.prompt import (
    CHAIN_SYSTEM_INSTRUCTION,
    EXECUTION_SEMANTICS,
    OUTPUT_CONTRACT_HINT,
    PROMPT_VERSION,
    REPAIR_VERSION,
    build_chain_prompt,
    build_repair_message,
    build_rewrite_prompt,
    chain_state,
    messages_sha256,
    repair_issue_lines,
    repair_parse_line,
)
from analytics_agent.chain.adapter import MAX_PROMPT_BYTES
from analytics_agent.chain.step import STEP_BUDGET, Materialized, step_context, validate_step
from analytics_agent.dynamic.models import ValidationIssue

from chain_support import (
    PACK_DIR,
    V04_DIR,
    continue_step,
    feb_bars,
    node,
    require_pack,
    scripted_steps,
)

# The two passages release chain2 added to the system text, word for word.
PASSAGE_REPLY = (
    "The reply is that step plan object itself: its top-level keys are "
    "disposition, continuation, nodes, materialize, outputs, unsupported, "
    "unresolved and private_scope. Never put it under output_contract or any "
    "other outer key."
)
PASSAGE_READ = (
    "a later step reads its result only by scanning the table "
    "chain.s<step>_<name>, which the schema package and the chain state list. "
    "Each step is a new graph: node ids of earlier steps do not exist in it, so "
    "inputs may name only nodes of the same step, and every branch starts from "
    "a scan node."
)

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


def test_system_text_carries_the_two_passages_of_v2() -> None:
    assert PROMPT_VERSION == "dynamic-chain-planner/v2"
    assert ("conforming to the dynamic-chain-step/v1 contract. " + PASSAGE_REPLY
            + ' A step with continuation "continue" materializes') in CHAIN_SYSTEM_INSTRUCTION
    assert ("binds no outputs; it is executed, and " + PASSAGE_READ
            + ' A step with continuation "final" materializes') in CHAIN_SYSTEM_INSTRUCTION
    assert CHAIN_SYSTEM_INSTRUCTION.count(PASSAGE_REPLY) == 1
    assert CHAIN_SYSTEM_INSTRUCTION.count(PASSAGE_READ) == 1
    assert "later steps read its result with a scan" not in CHAIN_SYSTEM_INSTRUCTION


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
    prior = [{"step": 1, "table": one.materialized.table, "observation": observation},
             {"step": 2, "table": two.table, "observation": observation}]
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
                            "observation": observation}])
    (entry,) = state["materialized"]
    assert list(entry) == ["step", "table", "read_with", "provenance", "observation"]
    assert entry["read_with"] == {
        "node_id": "<new id>", "op": "scan", "inputs": [],
        "params": {"op": "scan", "table": "chain.s1_feb_ohlc"}}
    assert state["step_index"] == 2 and state["steps_after_this_one"] == STEP_BUDGET - 2
    assert state["must_be_final"] is False
    assert chain_state(STEP_BUDGET, [])["must_be_final"] is True
    messages = build_chain_prompt(case, step_context(pack.context, [one.materialized]), state)
    user = messages[1].content
    assert "'chain.s1_feb_ohlc': {'columns': {'symbol': 'text NOT NULL'" in user
    assert repr(observation) in user
    assert "intermediate result computed by step 1 on the executor's data" in user
    # The node that produced the relation is not shown; the scan that reads it is.
    assert one.materialized.from_node == "ret"
    assert "from_node" not in user and "'ret'" not in user
    assert ("'read_with': {'node_id': '<new id>', 'op': 'scan', 'inputs': [], "
            "'params': {'op': 'scan', 'table': 'chain.s1_feb_ohlc'}}") in user
    # With an id of its own, read_with is a node a later step may use as it stands.
    scan = {**entry["read_with"], "node_id": "m"}
    later = validate_step(continue_step([scan], "m", "copy"), case,
                          step_context(pack.context, [one.materialized]), step_index=2)
    assert later.valid and later.materialized.table == "chain.s2_copy"


# -- release chain3: the first prompt and the repair message --------------------

# messages_sha256 of the first request of step 1, as the chain2-r2 records hold
# them (step.prompt_sha256 of call-001.json, job 1117878). The rewrite loop must
# not change the first prompt.
CHAIN2_R2_FIRST_PROMPT_SHA256 = {
    "dev-v02-f1-news-lite":
        "3600f3eefb303f102b657f4327a871d152db5001bcbd3ff8e187d2ff7cdc0933",
    "dev-v02-f2-pair-aapl-nvda":
        "3c400f24a5998a50e0fbe2b6c4810e0b0abf195cf9fb110050fbb72f0d03aeaf",
    "dev-v02-f2-single-aapl":
        "ada1439493b6345c1c3a7c742b86c6644414d3e73d0bba289e92f4b37d80a50c",
    "dev-v02-f3-income-news-lite":
        "1ba34cf7dd5ce56ab0951163882f2d27e2b29b8bd23e598224b3a7139c0b2ee0",
    "chain-scripted-aapl-feb":
        "7c11e36408ebf00406cd652313d12a0ac85ced2b29316e5c8072f8a1d3def9ab",
}

# The repair message as RELEASE-SPEC-chain3 states it, copied from its fenced
# block. The first two report lines are the spec's templates; the expected
# message of a test replaces them with the lines that test expects.
SPEC_REPAIR_BLOCK = """\
Your reply above was refused, so nothing from it was run. The validator reported:
- <code> at <path>: <message>
  - at <position>: <message> [<type>]

The validator stops at the first layer that fails, so other issues may be reported after these are fixed.
In a path, $ is the whole reply, nodes[...] holds a node_id and outputs[...] an output name; every other number is a list position counted from 0.
In a position, a word that repeats an op or kind value, as in params.derive, names the variant that was checked and is not a key in your JSON.
In a continue step the root that every node must lead to is the node named by materialize[0].from, and a continue step binds no outputs.

Write the step plan again as one complete JSON object that fixes every issue listed and still follows the contract and the request above.
Output JSON only, no prose, no code fences."""

# The spec's example: the two lines the refused f3-income-news-lite seed-0
# reply of chain2-r2 gets.
SPEC_EXAMPLE_LINES = [
    "- SCHEMA_INVALID at $: step failed contract validation: 1 errors; types: value_error",
    "  - at nodes.2.params.aggregate.measures.0: Value error, only first/last may carry "
    "order_by [value_error]",
]


def spec_repair_message(lines: list[str]) -> str:
    """The spec's repair message with ``lines`` in place of the two templates."""

    block = SPEC_REPAIR_BLOCK.split("\n")
    assert block[1] == "- <code> at <path>: <message>"
    assert block[2] == "  - at <position>: <message> [<type>]"
    return "\n".join([block[0], *lines, *block[3:]])


def f3_like_reply() -> dict:
    """A continue step whose third node carries the f3 reply's contract error:
    a max measure with an order_by."""

    aggregate = node("agg", "aggregate", ["feb"], group_by=[], measures=[{
        "name": "latest", "func": "max", "column": "timestamp",
        "declared_type": "timestamp",
        "order_by": [{"column": "timestamp", "direction": "desc"}],
    }])
    return continue_step(feb_bars() + [aggregate], "agg")


def test_the_first_prompt_did_not_change() -> None:
    pack = require_pack()
    context = step_context(pack.context, [])
    assert set(pack.cases) == set(CHAIN2_R2_FIRST_PROMPT_SHA256)
    for case_id, expected in CHAIN2_R2_FIRST_PROMPT_SHA256.items():
        messages = build_chain_prompt(pack.cases[case_id], context, chain_state(1, [], 3))
        assert [m.role for m in messages] == ["system", "user"]
        assert messages_sha256(messages) == expected, case_id


def test_the_repair_message_is_the_spec_text_byte_for_byte() -> None:
    expected = spec_repair_message(SPEC_EXAMPLE_LINES)
    assert build_repair_message(SPEC_EXAMPLE_LINES) == expected
    assert build_repair_message(SPEC_EXAMPLE_LINES).encode("utf-8") == expected.encode("utf-8")


def test_the_spec_example_comes_out_of_the_validator() -> None:
    pack = require_pack()
    case = pack.cases["dev-v02-f3-income-news-lite"]
    result = validate_step(f3_like_reply(), case, pack.context, step_index=1)
    assert not result.valid and result.layer == "contract"
    lines = repair_issue_lines(result.issues, result.contract_errors,
                               result.contract_error_count)
    assert lines == SPEC_EXAMPLE_LINES
    assert build_repair_message(lines) == spec_repair_message(SPEC_EXAMPLE_LINES)


def _issue(code: str, path: str = "$", message: str = "m") -> ValidationIssue:
    return ValidationIssue(code=code, path=path, message=message)


def test_an_issue_line_and_its_contract_error_lines() -> None:
    issue = _issue("LITERAL_DOMAIN_UNKNOWN", "nodes[feb].params.predicates[0]",
                   "literal is not allowed")
    assert repair_issue_lines([issue]) == [
        "- LITERAL_DOMAIN_UNKNOWN at nodes[feb].params.predicates[0]: literal is not allowed"]
    errors = [{"loc": "surprise", "type": "extra_forbidden",
               "msg": "Extra inputs are not permitted"}]
    # Contract-error lines go under SCHEMA_INVALID only.
    assert repair_issue_lines([issue], errors, 1) == [
        "- LITERAL_DOMAIN_UNKNOWN at nodes[feb].params.predicates[0]: literal is not allowed"]
    schema = _issue("SCHEMA_INVALID", "$", "step failed contract validation: 1 errors; "
                    "types: extra_forbidden")
    assert repair_issue_lines([schema], errors, 1) == [
        "- SCHEMA_INVALID at $: step failed contract validation: 1 errors; types: extra_forbidden",
        "  - at surprise: Extra inputs are not permitted [extra_forbidden]",
    ]


def test_an_empty_position_is_written_as_dollar() -> None:
    errors = [{"loc": "", "type": "value_error", "msg": "Value error, x"}]
    assert repair_issue_lines([_issue("SCHEMA_INVALID")], errors, 1)[1] == \
        "  - at $: Value error, x [value_error]"


def test_a_contract_error_message_is_cut_at_300_characters() -> None:
    message = "a" * 299 + "b" + "c" * 100
    errors = [{"loc": "nodes.0", "type": "value_error", "msg": message}]
    line = repair_issue_lines([_issue("SCHEMA_INVALID")], errors, 1)[1]
    assert line == "  - at nodes.0: " + "a" * 299 + "b" + " [value_error]"
    short = [{"loc": "nodes.0", "type": "value_error", "msg": "a" * 300}]
    assert repair_issue_lines([_issue("SCHEMA_INVALID")], short, 1)[1] == \
        "  - at nodes.0: " + "a" * 300 + " [value_error]"


def _more_line(line: str) -> str:
    # The spec quotes the line as "(N more not shown)" without saying whether it
    # carries the list's dash, so only the words and N are pinned here.
    return line.strip().lstrip("-").strip()


def test_more_than_eight_lines_of_either_kind_are_cut() -> None:
    issues = [_issue(f"CODE_{n}", f"nodes[n{n}]", f"message {n}") for n in range(11)]
    lines = repair_issue_lines(issues)
    assert lines[:8] == [f"- CODE_{n} at nodes[n{n}]: message {n}" for n in range(8)]
    assert len(lines) == 9 and _more_line(lines[8]) == "(3 more not shown)"
    assert not lines[8].startswith(" ")

    errors = [{"loc": f"nodes.{n}.x", "type": "extra_forbidden", "msg": "Extra inputs are "
               "not permitted"} for n in range(64)]
    lines = repair_issue_lines([_issue("SCHEMA_INVALID")], errors, 90)
    assert lines[1:9] == [f"  - at nodes.{n}.x: Extra inputs are not permitted "
                          "[extra_forbidden]" for n in range(8)]
    # N counts every contract error, also those the record does not list.
    assert len(lines) == 10 and _more_line(lines[9]) == "(82 more not shown)"
    assert lines[9].startswith("  ")

    exactly = repair_issue_lines([_issue("SCHEMA_INVALID")], errors[:8], 8)
    assert len(exactly) == 9 and not any("more not shown" in line for line in exactly)
    assert len(repair_issue_lines(issues[:8])) == 8


# -- release chain7: detail lines under an issue --------------------------------

def test_the_repair_version_is_v2() -> None:
    assert REPAIR_VERSION == "dynamic-chain-repair/v2"
    assert PROMPT_VERSION == "dynamic-chain-planner/v2"


def test_the_detail_budget_and_the_cut_of_repair_issue_lines() -> None:
    issues = [_issue(f"C{n}", f"nodes[n{n}]", "m") for n in range(10)]
    details = [[f"  - d{n}.{k}" for k in range(3)] for n in range(10)]
    lines = repair_issue_lines(issues, details=details)
    assert lines == [
        "- C0 at nodes[n0]: m", "  - d0.0", "  - d0.1", "  - d0.2",
        "- C1 at nodes[n1]: m", "  - d1.0", "  - d1.1", "  - d1.2",
        "- C2 at nodes[n2]: m", "  - d2.0", "  - d2.1", "  (1 more not shown)",
        *[item for n in range(3, 8) for item in (f"- C{n} at nodes[n{n}]: m",
                                                 "  (3 more not shown)")],
        "(2 more not shown)",
    ]
    # Without details, or with empty ones, the lines are those of chain3.
    assert repair_issue_lines(issues, details=[[] for _ in issues]) == \
        repair_issue_lines(issues)
    # A detail line over the cap is cut there.
    long = repair_issue_lines(issues[:1], details=[["  - " + "x" * 400]])
    assert long[1] == "  - " + "x" * (300 - 4)


def test_the_two_parse_lines() -> None:
    assert repair_parse_line("CONTENT_PARSE_FAILURE", "duplicate JSON key") == \
        "- CONTENT_PARSE_FAILURE at $: duplicate JSON key"
    assert repair_parse_line("CONTENT_PARSE_FAILURE", "malformed JSON") == \
        "- CONTENT_PARSE_FAILURE at $: malformed JSON"
    # A strict parse that, against expectation, raises nothing.
    assert repair_parse_line("CONTENT_PARSE_FAILURE", None) == \
        "- CONTENT_PARSE_FAILURE at $: not strict JSON"
    assert repair_parse_line("CONTENT_NOT_OBJECT") == \
        "- CONTENT_NOT_OBJECT at $: the reply is JSON but not an object"


def test_the_rewrite_prompt_is_four_messages() -> None:
    pack = require_pack()
    case = pack.cases["chain-scripted-aapl-feb"]
    first = build_chain_prompt(case, pack.context, chain_state(1, []))
    repair = spec_repair_message(SPEC_EXAMPLE_LINES)
    rewrite = build_rewrite_prompt(first, '{"refused": true}', repair)
    assert [(m.role, m.content) for m in rewrite] == [
        (first[0].role, first[0].content), (first[1].role, first[1].content),
        ("assistant", '{"refused": true}'), ("user", repair)]


# -- release chain9: the worked example ----------------------------------------

E4D48CC = "e4d48cc"
BLOCK = '{"purpose":"made-up block","request":"For ZZA ...","step_plan":{"a":1}}'


def _states(pack) -> list[tuple[object, object, dict]]:
    """Every pack case (the four development cases and the scripted one) at
    every step index k = 1..STEP_BUDGET, with k-1 earlier steps in the chain
    state and the context listing their tables."""

    first = scripted_steps()[0]
    validation = validate_step(first, pack.cases["chain-scripted-aapl-feb"], pack.context,
                               step_index=1)
    relation = validation.materialized
    combos = []
    for case in pack.cases.values():
        for k in range(1, STEP_BUDGET + 1):
            materialized = [Materialized(i, relation.name, relation.from_node, relation.columns)
                            for i in range(1, k)]
            prior = [{"step": m.step_index, "table": m.table,
                      "observation": f"rows=1\npreview=[{{\"step\": {m.step_index}}}]"}
                     for m in materialized]
            combos.append((case, step_context(pack.context, materialized),
                           chain_state(k, prior, STEP_BUDGET)))
    return combos


def _old_prompt_module(tmp_path):
    """build_chain_prompt as it stood at e4d48cc, imported under another name."""

    import importlib.util
    import subprocess

    from chain_support import REPO

    try:
        source = subprocess.run(
            ["git", "-C", str(REPO), "show", f"{E4D48CC}:src/analytics_agent/chain/prompt.py"],
            check=True, capture_output=True, text=True).stdout
    except (OSError, subprocess.CalledProcessError):
        pytest.skip(f"git cannot show {E4D48CC}")
    path = tmp_path / "chain_prompt_e4d48cc.py"
    path.write_text(source, encoding="utf-8")
    spec = importlib.util.spec_from_file_location("chain_prompt_e4d48cc", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_no_worked_example_is_byte_identical(tmp_path) -> None:
    pack = require_pack()
    old = _old_prompt_module(tmp_path)
    combos = _states(pack)
    assert len(combos) == len(pack.cases) * STEP_BUDGET == 15
    for case, context, state in combos:
        before = old.build_chain_prompt(case, context, state)
        for now in (build_chain_prompt(case, context, state),
                    build_chain_prompt(case, context, state, worked_example=None)):
            assert [(m.role, m.content) for m in now] == [(m.role, m.content) for m in before]
            assert messages_sha256(now) == messages_sha256(before)


def test_worked_example_line_position() -> None:
    pack = require_pack()
    for case, context, state in _states(pack):
        plain = build_chain_prompt(case, context, state)
        shown = build_chain_prompt(case, context, state, worked_example=BLOCK)
        assert shown[0].content == plain[0].content == CHAIN_SYSTEM_INSTRUCTION
        lines = shown[1].content.split("\n")
        assert len(lines) == 12 and len(plain[1].content.split("\n")) == 11
        assert lines[7].startswith("policy: ")
        assert lines[8] == f"worked_example: {BLOCK},"
        assert lines[9].startswith("chain_state: ")
        assert [line for line in lines if line.startswith("worked_example: ")] == [lines[8]]
        assert "\n".join(lines[:8] + lines[9:]) == plain[1].content
        assert len(shown[1].content.encode()) - len(plain[1].content.encode()) == \
            len(BLOCK.encode()) + 18


@pytest.mark.parametrize("bad", ["", "a\nb", "a\rb", "a b", "a b", "a\x85b",
                                 "a\x0bb", "a\x1cb", 7, b"bytes"])
def test_worked_example_is_one_line(bad) -> None:
    pack = require_pack()
    case, context, state = _states(pack)[0]
    with pytest.raises(ValueError):
        build_chain_prompt(case, context, state, worked_example=bad)


def test_rewrite_carries_the_block() -> None:
    pack = require_pack()
    case, context, state = _states(pack)[1]
    first = build_chain_prompt(case, context, state, worked_example=BLOCK)
    rewrite = build_rewrite_prompt(first, '{"x": 1}', build_repair_message(["- X at $: y"]))
    assert rewrite[1] == first[1] and f"\nworked_example: {BLOCK},\n" in rewrite[1].content
