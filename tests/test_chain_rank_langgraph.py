"""deploy/soc/stack/chain-rank-langgraph.py (release chain9, line L).

The tests of the file's own functions run in the main test environment, without
the library (the script imports langgraph only inside main).  The tests that
need the library start the script with the line's interpreter, given by
CHAIN_RANK_LANGGRAPH_PYTHON, and are skipped when it is not set.

The two made-up demonstrations are the fixture of tests/fixtures/chain9-memory
(tickers ZZA and ZZB); the script embeds the texts it is given, so the fixture's
requests are used as the item and query texts directly.
"""

from __future__ import annotations

import importlib.util
import json
import math
import os
import subprocess
import sys
from pathlib import Path

import pytest

from analytics_agent.chain.memory import ranker_environment
from analytics_agent.learning.sqlite_store import tokenize as store_tokenize

from chain_support import REPO

STACK = REPO / "deploy" / "soc" / "stack"
SCRIPT = STACK / "chain-rank-langgraph.py"
IN_FILE = STACK / "chain-rank-langgraph.in"
MACOS_REQUIREMENTS = STACK / "chain-rank-langgraph.requirements-macos-arm64.txt"
LINUX_REQUIREMENTS = STACK / "chain-rank-langgraph.requirements-linux-x86_64.txt"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "chain9-memory"
INTERPRETER = os.environ.get("CHAIN_RANK_LANGGRAPH_PYTHON")


def load_script():
    spec = importlib.util.spec_from_file_location("chain_rank_langgraph", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ranker = load_script()
needs_library = pytest.mark.skipif(not INTERPRETER,
                                   reason="CHAIN_RANK_LANGGRAPH_PYTHON is not set")


# -- helpers --------------------------------------------------------------------------

def request(items, queries, options=None) -> dict:
    return {"version": "chain9-rank/v1",
            "items": [{"id": item_id, "text": text} for item_id, text in items],
            "queries": [{"id": query_id, "text": text} for query_id, text in queries],
            "options": options or {}}


def payload(value) -> bytes:
    return value if isinstance(value, bytes) else json.dumps(value).encode("utf-8")


def run_script(value, *, work: Path, interpreter: str | None = None):
    work.mkdir(mode=0o700, parents=True, exist_ok=True)
    return subprocess.run([interpreter or sys.executable, "-I", "-X", "utf8", "-B", str(SCRIPT)],
                          input=payload(value), cwd=str(work), capture_output=True,
                          timeout=120)


def run_with_the_library(value, *, work: Path):
    work.mkdir(mode=0o700, parents=True, exist_ok=True)
    env = ranker_environment(work)
    return subprocess.run([INTERPRETER, "-I", "-X", "utf8", "-B", str(SCRIPT)],
                          input=payload(value), cwd=str(work), env=env,
                          capture_output=True, timeout=120)


def answer_of(result) -> dict:
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")[-2000:]
    return json.loads(result.stdout.decode("utf-8"))


def demo_requests() -> list[tuple[str, str]]:
    collection = json.loads((FIXTURES / "demonstrations.json").read_text("utf-8"))
    return [(entry["demo_id"], entry["case"]["request"])
            for entry in collection["demonstrations"]]


# -- the file's own functions (no library) --------------------------------------------

TOKEN_TEXTS = [
    "For ZZA, report the swing in percent.",
    "UPPER lower MixedCase",
    "a_b c-d e.f",
    "123 456 789",
    "naive cafe naive",
    "Q1/Q2 (Q3)",
    "",
    "line\nbreak\ttab",
]


def test_tokenize_is_the_store_s_rule() -> None:
    for text in TOKEN_TEXTS:
        assert ranker.tokenize(text) == store_tokenize(text)
    assert ranker.tokenize("Ünïcode ßtraße") == ("ünïcode", "sstrasse")


def test_vocabulary_is_sorted_and_shared_by_items_and_queries() -> None:
    items = [("ep-1", "beta alpha"), ("ep-2", "gamma")]
    queries = [("q1", "alpha delta"), ("q2", "")]
    assert ranker.vocabulary(items, queries) == ["alpha", "beta", "delta", "gamma"]


def test_make_embed_is_the_presence_vector() -> None:
    vocabulary_ = ["a", "b", "c"]
    embed = ranker.make_embed(3, {token: index for index, token in enumerate(vocabulary_)})
    assert embed(["a c", "b", ""]) == [[1.0, 0.0, 1.0], [0.0, 1.0, 0.0], [0.0, 0.0, 0.0]]


def test_closed_form() -> None:
    assert ranker.closed_form(frozenset("ab"), frozenset("ab")) == 1.0
    assert ranker.closed_form(frozenset("ab"), frozenset("ac")) == 0.5
    assert ranker.closed_form(frozenset("a"), frozenset("ab")) == pytest.approx(1 / math.sqrt(2))
    assert ranker.closed_form(frozenset("a"), frozenset("c")) is None
    assert ranker.closed_form(frozenset(), frozenset("a")) is None


def test_library_stdout_to_stderr_keeps_the_protocol_stream_clean(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    code = (
        "import importlib.util, json, os, sys\n"
        f"spec = importlib.util.spec_from_file_location('r', {str(SCRIPT)!r})\n"
        "module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)\n"
        "with module.library_stdout_to_stderr():\n"
        "    print('python noise')\n"
        "    os.write(1, b'fd noise\\n')\n"
        "sys.stdout.write('{\"ok\": true}')\n")
    result = subprocess.run([sys.executable, "-c", code], cwd=str(work),
                            capture_output=True, timeout=120)
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")[-2000:]
    assert result.stdout == b'{"ok": true}'
    assert b"python noise" in result.stderr and b"fd noise" in result.stderr


def test_a_non_utf8_id_fails_before_the_library(tmp_path: Path) -> None:
    value = request([("ep-1", "alpha")], [("q1", "beta")])
    value["queries"][0]["id"] = "\ud800"
    data = json.dumps(value).encode("utf-8")  # the escape is ASCII on the wire
    result = run_script(data, work=tmp_path / "work")
    assert result.returncode == 1 and result.stdout == b""
    lines = result.stderr.decode("utf-8").splitlines()
    assert len(lines) == 1 and lines[0].startswith("RANK_FAILED ")
    assert "not UTF-8" in lines[0]


def two_items() -> dict:
    return request([("ep-1", "alpha beta"), ("ep-2", "gamma")], [("q1", "alpha")])


def test_parse_request_accepts_a_valid_request() -> None:
    assert ranker.parse_request(two_items()) == (
        [("ep-1", "alpha beta"), ("ep-2", "gamma")], [("q1", "alpha")])


def _extra_key(raw):
    raw["extra"] = 1


def _missing_options(raw):
    del raw["options"]


def _wrong_version(raw):
    raw["version"] = "chain9-rank/v0"


def _items_not_a_list(raw):
    raw["items"] = {}


def _items_empty(raw):
    raw["items"] = []


def _items_too_many(raw):
    raw["items"] = [{"id": f"ep-{n:03d}", "text": "alpha"} for n in range(101)]


def _item_shapes(raw):
    raw["items"][0] = "ep-1"


def _item_extra_key(raw):
    raw["items"][0]["extra"] = 1


def _item_id_empty(raw):
    raw["items"][0]["id"] = ""


def _item_text_not_a_string(raw):
    raw["items"][0]["text"] = 1


def _item_duplicate_id(raw):
    raw["items"][1]["id"] = "ep-1"


def _items_not_in_id_order(raw):
    raw["items"] = [{"id": "ep-2", "text": "alpha"}, {"id": "ep-1", "text": "beta"}]


def _queries_empty(raw):
    raw["queries"] = []


def _query_duplicate_id(raw):
    raw["queries"].append({"id": "q1", "text": "beta"})


def _options_not_an_object(raw):
    raw["options"] = []


def _option_value_not_a_string(raw):
    raw["options"] = {"mode": 1}


def _unknown_option(raw):
    raw["options"] = {"mode": "ok"}


@pytest.mark.parametrize("mutate", [
    _extra_key, _missing_options, _wrong_version, _items_not_a_list, _items_empty,
    _items_too_many, _item_shapes, _item_extra_key, _item_id_empty, _item_text_not_a_string,
    _item_duplicate_id, _items_not_in_id_order, _queries_empty, _query_duplicate_id,
    _options_not_an_object, _option_value_not_a_string, _unknown_option,
])
def test_parse_request_rejects_bad_requests(mutate) -> None:
    raw = two_items()
    mutate(raw)
    with pytest.raises(ranker.RequestError):
        ranker.parse_request(raw)


def test_parse_request_rejects_a_non_object() -> None:
    with pytest.raises(ranker.RequestError):
        ranker.parse_request([])


# -- failures that happen before the library is imported ------------------------------

def test_a_bad_request_fails_without_the_library(tmp_path: Path) -> None:
    result = run_script(request([("ep-1", "alpha")], [("q1", "beta")], {"mode": "ok"}),
                        work=tmp_path / "work")
    assert result.returncode == 1
    assert result.stdout == b""
    lines = result.stderr.decode("utf-8").splitlines()
    assert len(lines) == 1 and lines[0].startswith("RANK_FAILED ")
    assert "unknown option" in lines[0]


def test_a_request_without_any_token_fails(tmp_path: Path) -> None:
    for value in (request([("ep-1", "")], [("q1", "")]),
                  request([("ep-1", "!!!")], [("q1", "??")])):
        result = run_script(value, work=tmp_path / "work")
        assert result.returncode == 1 and result.stdout == b""
        assert result.stderr.decode("utf-8").splitlines()[0].startswith("RANK_FAILED ")
        assert "no text has a token" in result.stderr.decode("utf-8")


def test_broken_json_fails(tmp_path: Path) -> None:
    result = run_script(b'{"version": "chain9-rank/v1",', work=tmp_path / "work")
    assert result.returncode == 1 and result.stdout == b""
    assert result.stderr.decode("utf-8").splitlines()[0].startswith("RANK_FAILED ")


# -- the ranking process (the library) ------------------------------------------------

@needs_library
def test_the_two_made_up_demonstrations_rank_themselves_first(tmp_path: Path) -> None:
    demos = demo_requests()
    assert len(demos) == 2
    result = run_with_the_library(request(demos, demos), work=tmp_path / "work")
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")[-2000:]
    answer = answer_of(result)
    assert answer["version"] == "chain9-rank/v1"
    assert len(result.stdout.decode("utf-8").split("\n")) == 1  # the JSON, nothing else
    for demo_id, _text in demos:
        entries = answer["rankings"][demo_id]
        scores = {entry["id"]: entry["score"] for entry in entries}
        assert sorted(scores) == sorted(item_id for item_id, _t in demos)
        assert scores[demo_id] == pytest.approx(1.0)
        others = [score for item_id, score in scores.items() if item_id != demo_id]
        assert all(score is None or score < 1.0 for score in others)
        assert max(score for score in scores.values() if score is not None) == scores[demo_id]

    backend = answer["backend"]
    assert backend["name"] == "langgraph"
    assert backend["library"].startswith("langgraph-checkpoint ")
    assert isinstance(backend["langchain_core"], str) and backend["langchain_core"]
    assert isinstance(backend["numpy"], str) and backend["numpy"]
    assert backend["vectorizer"] == "token-presence/v1"
    assert backend["distance"] == "cosine"
    assert backend["store"] == "InMemoryStore"
    assert backend["dims"] > 0
    assert len(json.dumps(backend, separators=(",", ":"))) <= 4000


@needs_library
def test_the_same_answer_twice(tmp_path: Path) -> None:
    demos = demo_requests()
    value = request(demos, [("q1", demos[0][1]), ("q2", "swing percent close")])
    first = answer_of(run_with_the_library(value, work=tmp_path / "one"))
    second = answer_of(run_with_the_library(value, work=tmp_path / "two"))
    assert first == second
    assert [entry["score"] for entry in first["rankings"]["q2"]] == \
        [entry["score"] for entry in second["rankings"]["q2"]]


@needs_library
def test_scores_are_the_closed_form(tmp_path: Path) -> None:
    items = [("ep-1", "a b"), ("ep-2", "a"), ("ep-3", "b b"), ("ep-4", "c")]
    queries = [("q1", "a b"), ("q2", "a"), ("q3", "b c"), ("q4", "!!")]
    answer = answer_of(run_with_the_library(request(items, queries), work=tmp_path / "work"))
    for query_id, query_text in queries:
        query_tokens = frozenset(ranker.tokenize(query_text))
        for entry in answer["rankings"][query_id]:
            item_text = dict(items)[entry["id"]]
            expected = ranker.closed_form(query_tokens, frozenset(ranker.tokenize(item_text)))
            assert entry["score"] == expected or (
                expected is not None and abs(entry["score"] - expected) <= 1e-9)


@needs_library
def test_an_item_without_a_shared_token_is_null(tmp_path: Path) -> None:
    items = [("ep-1", "alpha beta"), ("ep-2", "gamma")]
    answer = answer_of(run_with_the_library(
        request(items, [("q1", "alpha")]), work=tmp_path / "work"))
    scores = {entry["id"]: entry["score"] for entry in answer["rankings"]["q1"]}
    assert scores["ep-1"] is not None and scores["ep-2"] is None


@needs_library
def test_a_query_without_tokens_is_null_for_every_item(tmp_path: Path) -> None:
    items = [("ep-1", "alpha beta"), ("ep-2", "gamma")]
    answer = answer_of(run_with_the_library(
        request(items, [("q1", "!!!")]), work=tmp_path / "work"))
    assert answer["rankings"]["q1"] == [{"id": "ep-1", "score": None},
                                        {"id": "ep-2", "score": None}]


@needs_library
def test_every_item_id_is_in_every_ranking(tmp_path: Path) -> None:
    items = [("ep-1", "alpha beta"), ("ep-2", "gamma delta"), ("ep-3", "epsilon")]
    queries = [("q1", "alpha"), ("q2", "gamma epsilon")]
    answer = answer_of(run_with_the_library(request(items, queries), work=tmp_path / "work"))
    item_ids = [item_id for item_id, _text in items]
    assert sorted(answer["rankings"]) == [query_id for query_id, _text in queries]
    for entries in answer["rankings"].values():
        assert len(entries) == len(item_ids)
        assert sorted(entry["id"] for entry in entries) == item_ids


SANDBOX_EXEC = Path("/usr/bin/sandbox-exec")


def sandbox_profile(work: Path) -> str:
    """Read everything, write only under the working directory."""

    return ("(version 1)\n"
            "(allow default)\n"
            "(deny file-write*)\n"
            f'(allow file-write* (subpath "{os.path.realpath(work)}"))\n')


def run_under_sandbox(profile: Path, argv: list[str], *, work: Path, env: dict,
                      stdin: bytes | None = None):
    return subprocess.run([str(SANDBOX_EXEC), "-f", str(profile), *argv],
                          input=stdin, cwd=str(work), env=env, capture_output=True,
                          timeout=120)


@needs_library
def test_a_run_under_the_protocol_environment_writes_nothing_outside_work(
        tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir(mode=0o700)
    env = ranker_environment(work)
    assert env["HOME"] == str(work) and env["HF_HUB_OFFLINE"] == "1"
    if not SANDBOX_EXEC.exists():
        pytest.skip("sandbox-exec is not on this machine")
    profile = tmp_path / "ranker.sb"
    profile.write_text(sandbox_profile(work), "utf-8")
    result = run_under_sandbox(
        profile, [INTERPRETER, "-I", "-X", "utf8", "-B", str(SCRIPT)], work=work, env=env,
        stdin=payload(request([("ep-1", "alpha")], [("q1", "alpha")])))
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")[-2000:]
    assert json.loads(result.stdout.decode("utf-8"))["rankings"]["q1"][0]["score"] \
        == pytest.approx(1.0)
    assert sorted(str(path.relative_to(work)) for path in work.rglob("*")) == []
    # The profile itself: a write outside the working directory is denied (so
    # this test would catch a dependency that writes to an absolute path), and
    # the same profile allows the working directory.
    outside = tmp_path / "outside"
    outside.mkdir()
    denied = run_under_sandbox(
        profile, [INTERPRETER, "-c", f'open({str(outside / "written")!r}, "w").write("x")'],
        work=work, env=env)
    assert denied.returncode != 0 and not (outside / "written").exists()
    allowed = run_under_sandbox(
        profile, [INTERPRETER, "-c", f'open({str(work / "written")!r}, "w").write("x")'],
        work=work, env=env)
    assert allowed.returncode == 0 and (work / "written").is_file()
    (work / "written").unlink()


# -- the pinned requirement files ------------------------------------------------------

def test_the_requirements_files_pin_langgraph_checkpoint_4_3_2() -> None:
    assert IN_FILE.read_text("utf-8") == "langgraph-checkpoint==4.3.2\n"
    for path in (MACOS_REQUIREMENTS, LINUX_REQUIREMENTS):
        lines = path.read_text("utf-8").splitlines()
        pinned = [line for line in lines if "==" in line]
        assert len(pinned) == 35
        assert "langgraph-checkpoint==4.3.2 \\" in pinned
        for number, line in enumerate(lines):
            if "==" in line:
                assert line.endswith(" \\"), line
                assert lines[number + 1].startswith("    --hash=sha256:"), line
