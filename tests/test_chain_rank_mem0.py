"""Tests for line M's ranking script (release chain9, `deploy/soc/stack/chain-rank-mem0.py`).

The script's own checks and answer helpers run in the main test environment and must not
need `mem0ai`.  The tests that start the real ranking script need the line's interpreter,
given by `CHAIN_RANK_MEM0_PYTHON`, and the fastembed cache of the line, given by
`CHAIN_RANK_MEM0_MODEL_DIR` (default: `<project>/.models/chain9-rank-mem0`); they are
skipped when either is absent.

Both protocol and environment are BRIEF.md sections 4.2 to 4.4.  The made-up
demonstrations of `tests/fixtures/chain9-memory/demonstrations.json` are the test data;
their episodes carry no family, feedback or error fields, so the demonstration's
`retrieval_text` is its request text.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import importlib.util
import json
import math
import os
import subprocess
import sys
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent
WORKTREE = TESTS.parent
SCRIPT = WORKTREE / "deploy" / "soc" / "stack" / "chain-rank-mem0.py"
FIXTURES = TESTS / "fixtures" / "chain9-memory"
MODEL_DIR = Path(os.environ.get("CHAIN_RANK_MEM0_MODEL_DIR",
                               WORKTREE.parent / ".models" / "chain9-rank-mem0"))
RANKER_PYTHON = os.environ.get("CHAIN_RANK_MEM0_PYTHON")
SANDBOX_EXEC = Path("/usr/bin/sandbox-exec")
PROTOCOL = "chain9-rank/v1"

requires_library = pytest.mark.skipif(
    not RANKER_PYTHON, reason="CHAIN_RANK_MEM0_PYTHON is not set")
requires_model = pytest.mark.skipif(
    not RANKER_PYTHON or not MODEL_DIR.is_dir(),
    reason="CHAIN_RANK_MEM0_PYTHON is not set or the model directory is absent")
requires_sandbox = pytest.mark.skipif(
    sys.platform != "darwin" or not SANDBOX_EXEC.is_file(),
    reason="sandbox-exec is not available on this platform")


def _load_script():
    spec = importlib.util.spec_from_file_location("chain_rank_mem0", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MODULE = _load_script()


# -- requests ----------------------------------------------------------------------------

def make_request(items=None, queries=None, options=None) -> dict:
    items = [{"id": "a1", "text": "first text"}] if items is None else items
    queries = [{"id": "q1", "text": "first question"}] if queries is None else queries
    if options is None:
        options = {"model_dir": "/abs/model-dir"}
    return {"version": PROTOCOL, "items": items, "queries": queries, "options": options}


def parse(payload) -> dict:
    return MODULE.parse_request(json.dumps(payload).encode("utf-8"))


def ascending_items(count: int) -> list[dict]:
    return [{"id": f"i{index:03d}", "text": "text"} for index in range(count)]


def test_a_valid_request_is_read() -> None:
    request = make_request()
    parsed = parse(request)
    assert parsed["items"] == (("a1", "first text"),)
    assert parsed["queries"] == (("q1", "first question"),)
    assert parsed["model_dir"] == "/abs/model-dir"


@pytest.mark.parametrize("payload, reason", [
    ([], "REQUEST_SHAPE"),
    ({"version": PROTOCOL, "items": [], "queries": [{"id": "q1", "text": "x"}],
      "options": {"model_dir": "/m"}}, "ITEM_COUNT"),
    ({"version": PROTOCOL, "items": ascending_items(101),
      "queries": [{"id": "q1", "text": "x"}], "options": {"model_dir": "/m"}}, "ITEM_COUNT"),
    ({"version": PROTOCOL, "items": [{"id": "a", "text": "x"}, {"id": "a", "text": "y"}],
      "queries": [{"id": "q1", "text": "x"}], "options": {"model_dir": "/m"}}, "ITEM_DUPLICATE"),
    ({"version": PROTOCOL, "items": [{"id": "b", "text": "x"}, {"id": "a", "text": "y"}],
      "queries": [{"id": "q1", "text": "x"}], "options": {"model_dir": "/m"}}, "ITEM_ORDER"),
    ({"version": PROTOCOL, "items": [{"id": "", "text": "x"}],
      "queries": [{"id": "q1", "text": "x"}], "options": {"model_dir": "/m"}}, "ITEM_SHAPE"),
    ({"version": PROTOCOL, "items": [{"id": "a", "text": 7}],
      "queries": [{"id": "q1", "text": "x"}], "options": {"model_dir": "/m"}}, "ITEM_SHAPE"),
    ({"version": PROTOCOL, "items": [{"id": "a", "text": "x", "extra": 1}],
      "queries": [{"id": "q1", "text": "x"}], "options": {"model_dir": "/m"}}, "ITEM_SHAPE"),
    ({"version": PROTOCOL, "items": [{"id": "a", "text": "x"}], "queries": [],
      "options": {"model_dir": "/m"}}, "QUERY_COUNT"),
    ({"version": PROTOCOL, "items": [{"id": "a", "text": "x"}],
      "queries": [{"id": "q", "text": "x"}, {"id": "q", "text": "y"}],
      "options": {"model_dir": "/m"}}, "QUERY_DUPLICATE"),
    ({"version": "chain9-rank/v2", "items": [{"id": "a", "text": "x"}],
      "queries": [{"id": "q1", "text": "x"}], "options": {"model_dir": "/m"}},
     "REQUEST_VERSION"),
    ({"version": PROTOCOL, "items": [{"id": "a", "text": "x"}],
      "queries": [{"id": "q1", "text": "x"}], "options": {"model_dir": "/m"},
      "extra": True}, "REQUEST_SHAPE"),
    ({"version": PROTOCOL, "items": [{"id": "a", "text": "x"}]}, "REQUEST_SHAPE"),
    ({"version": PROTOCOL, "items": [{"id": "a", "text": "x"}],
      "queries": [{"id": "q1", "text": "x"}], "options": {}}, "OPTIONS_MODEL_DIR"),
    ({"version": PROTOCOL, "items": [{"id": "a", "text": "x"}],
      "queries": [{"id": "q1", "text": "x"}], "options": {"model_dir": ""}},
     "OPTIONS_MODEL_DIR"),
    ({"version": PROTOCOL, "items": [{"id": "a", "text": "x"}],
      "queries": [{"id": "q1", "text": "x"}],
      "options": {"model_dir": "/m", "other": "x"}}, "OPTIONS_UNKNOWN:other"),
    ({"version": PROTOCOL, "items": [{"id": "a", "text": "x"}],
      "queries": [{"id": "q1", "text": "x"}], "options": {"model_dir": 7}},
     "OPTIONS_SHAPE"),
    ({"version": PROTOCOL, "items": [{"id": "a", "text": "x"}],
      "queries": [{"id": "q1", "text": "x"}], "options": []}, "OPTIONS_SHAPE"),
])
def test_a_bad_request_is_refused(payload, reason: str) -> None:
    with pytest.raises(MODULE.RankFailed) as caught:
        parse(payload)
    assert caught.value.reason == reason


def test_a_non_json_or_non_utf8_request_is_refused() -> None:
    with pytest.raises(MODULE.RankFailed) as caught:
        MODULE.parse_request(b"{")
    assert caught.value.reason == "REQUEST_JSON"
    with pytest.raises(MODULE.RankFailed) as caught:
        MODULE.parse_request(b"\xff\xfe")
    assert caught.value.reason == "REQUEST_UTF8"


# -- the model directory and the library version ----------------------------------------

def test_find_onnx(tmp_path: Path) -> None:
    with pytest.raises(MODULE.RankFailed) as caught:
        MODULE.find_onnx(str(tmp_path / "absent"))
    assert caught.value.reason == "MODEL_DIR_MISSING"

    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(MODULE.RankFailed) as caught:
        MODULE.find_onnx(str(empty))
    assert caught.value.reason == "MODEL_DIR_EMPTY"

    two = tmp_path / "two"
    (two / "nested").mkdir(parents=True)
    (two / "one.onnx").write_bytes(b"x")
    (two / "nested" / "two.onnx").write_bytes(b"y")
    with pytest.raises(MODULE.RankFailed) as caught:
        MODULE.find_onnx(str(two))
    assert caught.value.reason == "MODEL_DIR_ONNX"

    one = tmp_path / "one"
    (one / "snapshot").mkdir(parents=True)
    weight = one / "snapshot" / "model.onnx"
    weight.write_bytes(b"weights")
    assert MODULE.find_onnx(str(one)) == str(weight)


def test_sha256_file(tmp_path: Path) -> None:
    path = tmp_path / "file.bin"
    path.write_bytes(b"abc")
    assert MODULE.sha256_file(str(path)) == (
        "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")


def test_only_mem0ai_2_2_1_is_accepted() -> None:
    try:
        installed = importlib.metadata.version("mem0ai")
    except importlib.metadata.PackageNotFoundError:
        installed = None
    if installed == MODULE.MEM0_VERSION:
        assert MODULE.check_library_version() == MODULE.MEM0_VERSION
    else:
        with pytest.raises(MODULE.RankFailed) as caught:
            MODULE.check_library_version()
        assert caught.value.reason == "MEM0_VERSION:" + (installed or "absent")


def test_the_bm25_check_needs_the_encoder() -> None:
    class SparseTextEmbedding:
        pass

    class Store:
        def __init__(self, slot=False, encoder=None, getter=True):
            self._has_bm25_slot = slot
            self._bm25_encoder = encoder
            if getter:
                self._get_bm25_encoder = lambda: encoder

    class Memory:
        def __init__(self, store):
            self.vector_store = store

    for store in (None, Store(slot=False, encoder=SparseTextEmbedding()),
                  Store(slot=True, encoder=None, getter=False),
                  Store(slot=True, encoder=None),
                  Store(slot=True, encoder=object())):
        memory = Memory(store) if store is not None else Memory(None)
        with pytest.raises(MODULE.RankFailed) as caught:
            MODULE._check_bm25(memory)
        assert caught.value.reason == "BM25_INACTIVE"

    MODULE._check_bm25(Memory(Store(slot=True, encoder=SparseTextEmbedding())))


# -- the answer helpers -----------------------------------------------------------------

ITEMS = ("i-a", "i-b")


def hit(episode_id: str, score: float, semantic: float = 0.5, bm25: float = 0.5,
        entity: float = 0.0) -> dict:
    return {"score": score, "metadata": {"episode_id": episode_id},
            "score_details": {"semantic_score": semantic, "bm25_score": bm25,
                              "entity_boost": entity}}


def search_result(*hits: dict) -> dict:
    return {"results": list(hits)}


def test_a_ranking_is_sorted_and_carries_the_parts() -> None:
    ranking, entity = MODULE._ranking_of(
        "q1", ITEMS, search_result(hit("i-b", 0.4, 0.3, 0.5), hit("i-a", 0.9, 0.8, 0.99)))
    assert [entry["id"] for entry in ranking] == ["i-a", "i-b"]
    assert ranking[0] == {"id": "i-a", "score": 0.9, "detail": {"semantic": 0.8, "bm25": 0.99}}
    assert entity is False


def test_a_tie_is_broken_by_the_episode_id() -> None:
    ranking, _ = MODULE._ranking_of(
        "q1", ITEMS, search_result(hit("i-b", 0.5), hit("i-a", 0.5)))
    assert [entry["id"] for entry in ranking] == ["i-a", "i-b"]


def test_an_entity_boost_is_reported() -> None:
    ranking, entity = MODULE._ranking_of(
        "q1", ITEMS, search_result(hit("i-a", 0.9, entity=0.25), hit("i-b", 0.4)))
    assert len(ranking) == 2 and entity is True


def test_a_missing_item_is_refused_with_the_query_and_count() -> None:
    with pytest.raises(MODULE.RankFailed) as caught:
        MODULE._ranking_of("f1-news-lite-s0", ITEMS, search_result(hit("i-a", 0.5)))
    assert caught.value.reason == "RESULTS_MISSING query=f1-news-lite-s0 missing=1"


@pytest.mark.parametrize("result, reason", [
    (search_result(hit("i-a", 0.5), hit("i-b", 0.4), hit("i-c", 0.3)),
     "SEARCH_UNKNOWN:q1"),
    (search_result(hit("i-a", 0.5), hit("i-a", 0.4), hit("i-b", 0.3)),
     "SEARCH_DUPLICATE:q1"),
    (search_result(hit("i-a", 0.5), {"score": None, "metadata": {"episode_id": "i-b"},
                                     "score_details": {"semantic_score": 0.1,
                                                       "bm25_score": 0.1}}),
     "SEARCH_SCORE:q1"),
    (search_result(hit("i-a", 0.5), {"score": 0.4, "metadata": {"episode_id": "i-b"}}),
     "SEARCH_DETAILS:q1"),
    (search_result(hit("i-a", 0.5), {"score": 0.4, "metadata": {"episode_id": "i-b"},
                                     "score_details": {"semantic_score": float("nan"),
                                                       "bm25_score": 0.1}}),
     "SEARCH_DETAILS:q1"),
    ({"results": "not a list"}, "SEARCH_SHAPE:q1"),
])
def test_a_bad_search_answer_is_refused(result, reason: str) -> None:
    with pytest.raises(MODULE.RankFailed) as caught:
        MODULE._ranking_of("q1", ITEMS, result)
    assert caught.value.reason == reason


def test_a_request_controlled_id_is_escaped_in_a_reason() -> None:
    payload = make_request(options={"model_dir": "/m", "bad\nforged": "x"})
    with pytest.raises(MODULE.RankFailed) as caught:
        parse(payload)
    assert caught.value.reason == "OPTIONS_UNKNOWN:bad\\nforged"
    with pytest.raises(MODULE.RankFailed) as caught:
        MODULE._ranking_of("q\nforged", ITEMS, search_result(hit("i-a", 0.5)))
    assert caught.value.reason == "RESULTS_MISSING query=q\\nforged missing=1"


def test_the_backend_is_flat_and_small() -> None:
    backend = MODULE._backend("a" * 64, False)
    assert backend["name"] == "mem0"
    assert backend["embedding_model"] == "BAAI/bge-small-en-v1.5"
    assert backend["embedding_repo"] == "Qdrant/bge-small-en-v1.5-onnx-Q"
    assert backend["embedding_file_sha256"] == "a" * 64
    assert (backend["dims"], backend["distance"]) == (384, "cosine")
    assert (backend["bm25"], backend["entities"]) == (True, False)
    assert backend["threshold"] == 0.0 and backend["store"] == "qdrant-local-memory"
    for value in backend.values():
        assert isinstance(value, (str, int, float, bool)) and not isinstance(value, type(None))
    assert len(json.dumps(backend, separators=(",", ":")).encode("utf-8")) <= 4000


# -- the scoring option (release chain9 variant) ---------------------------------------

class _FakeStore:
    _has_bm25_slot = True

    def _get_bm25_encoder(self):
        class SparseTextEmbedding:
            pass
        return SparseTextEmbedding()


class FakeMemory:
    """A stand-in library object: adds succeed, searches return the given hits."""

    def __init__(self, answers: dict) -> None:
        self.answers = answers
        self.added: list[tuple] = []
        self.vector_store = _FakeStore()

    def add(self, text, *, user_id, metadata, infer):
        self.added.append((metadata["episode_id"], text, user_id, infer))
        return {"results": [{"memory": text, "id": "memory-1", "event": "ADD"}]}

    def search(self, text, *, top_k, filters, threshold, explain):
        assert (top_k, filters, threshold, explain) == (
            2, {"user_id": MODULE.USER_ID}, MODULE.THRESHOLD, True)
        return self.answers[text]


FAKE_ITEMS = [{"id": "i-a", "text": "alpha"}, {"id": "i-b", "text": "beta"}]
FAKE_HITS = {"alpha": search_result(hit("i-a", 0.9, 0.8, 0.99), hit("i-b", 0.4, 0.3, 0.5))}


def fake_request(scoring=None) -> dict:
    options = {"model_dir": "/m"}
    if scoring is not None:
        options["scoring"] = scoring
    return parse(make_request(items=FAKE_ITEMS, queries=[{"id": "q1", "text": "alpha"}],
                              options=options))


def fixed_versions(monkeypatch) -> None:
    versions = {"mem0ai": "2.2.1", "qdrant-client": "1.20.0", "fastembed": "0.9.1",
                "onnxruntime": "1.23.2", "numpy": "2.5.5"}
    monkeypatch.setattr(MODULE, "_package_version", lambda name: versions[name])


def test_the_scoring_option_absent_keeps_todays_answer_bytes(monkeypatch) -> None:
    fixed_versions(monkeypatch)
    memory = FakeMemory(FAKE_HITS)
    answer = MODULE.rank_with_memory(memory, fake_request(), "f" * 64)
    expected = (
        '{"backend":{"bm25":true,"dims":384,"distance":"cosine",'
        '"embedding_file_sha256":"' + "f" * 64 + '",'
        '"embedding_model":"BAAI/bge-small-en-v1.5",'
        '"embedding_repo":"Qdrant/bge-small-en-v1.5-onnx-Q","entities":false,'
        '"fastembed":"0.9.1","library":"mem0ai 2.2.1","name":"mem0","numpy":"2.5.5",'
        '"onnxruntime":"1.23.2","qdrant_client":"1.20.0",'
        '"store":"qdrant-local-memory","threshold":0.0},'
        '"rankings":{"q1":[{"detail":{"bm25":0.99,"semantic":0.8},"id":"i-a",'
        '"score":0.9},{"detail":{"bm25":0.5,"semantic":0.3},"id":"i-b",'
        '"score":0.4}]},"version":"chain9-rank/v1"}')
    actual = json.dumps(answer, ensure_ascii=False, sort_keys=True,
                        separators=(",", ":"), allow_nan=False)
    assert actual == expected
    assert "scoring" not in actual
    assert memory.added == [("i-a", "alpha", MODULE.USER_ID, False),
                            ("i-b", "beta", MODULE.USER_ID, False)]


def test_the_scoring_option_hybrid_keeps_the_ranking_and_adds_one_backend_key(
        monkeypatch) -> None:
    fixed_versions(monkeypatch)
    absent = MODULE.rank_with_memory(FakeMemory(FAKE_HITS), fake_request(), "f" * 64)
    hybrid = MODULE.rank_with_memory(FakeMemory(FAKE_HITS), fake_request("hybrid"), "f" * 64)
    assert hybrid["rankings"] == absent["rankings"]
    assert hybrid["backend"] == {**absent["backend"], "scoring": "hybrid"}


SEMANTIC_HITS = {"alpha": search_result(hit("i-a", 0.9, 0.9, 0.9),
                                        hit("i-b", 0.85, 0.95, 0.75))}


def test_the_scoring_option_semantic_ranks_by_the_embedding_part(monkeypatch) -> None:
    fixed_versions(monkeypatch)
    answer = MODULE.rank_with_memory(FakeMemory(SEMANTIC_HITS), fake_request("semantic"),
                                     "f" * 64)
    assert answer["backend"]["scoring"] == "semantic"
    assert answer["rankings"]["q1"] == [
        {"id": "i-b", "score": 0.95,
         "detail": {"semantic": 0.95, "bm25": 0.75, "combined": 0.85}},
        {"id": "i-a", "score": 0.9,
         "detail": {"semantic": 0.9, "bm25": 0.9, "combined": 0.9}}]


def test_the_scoring_semantic_tie_is_broken_by_the_id(monkeypatch) -> None:
    fixed_versions(monkeypatch)
    hits = {"alpha": search_result(hit("i-b", 0.9, 0.5, 0.2), hit("i-a", 0.4, 0.5, 0.1))}
    answer = MODULE.rank_with_memory(FakeMemory(hits), fake_request("semantic"), "a" * 64)
    assert [entry["id"] for entry in answer["rankings"]["q1"]] == ["i-a", "i-b"]


def test_an_unknown_scoring_value_is_refused() -> None:
    with pytest.raises(MODULE.RankFailed) as caught:
        parse(make_request(options={"model_dir": "/m", "scoring": "cosine"}))
    assert caught.value.reason == "OPTIONS_SCORING"


def test_an_unknown_scoring_value_fails_the_process(tmp_path: Path) -> None:
    request = make_request(options={"model_dir": "/m", "scoring": "cosine"})
    completed = run_script(request, tmp_path / "work", sys.executable)
    assert completed.returncode == 1 and completed.stdout == b""
    assert completed.stderr.decode("utf-8").splitlines()[0] == "RANK_FAILED OPTIONS_SCORING"


# -- starting the script ----------------------------------------------------------------

def protocol_env(work: Path) -> dict:
    """The environment of BRIEF.md 4.4 (WORK is the working directory)."""

    return {
        "PATH": "/usr/bin:/bin",
        "HOME": str(work),
        "TMPDIR": str(work / "tmp"),
        "LANG": "C",
        "MEM0_TELEMETRY": "false",
        "MEM0_DIR": str(work / "mem0"),
        "HF_HOME": str(work / "hf"),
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
        "HTTP_PROXY": "http://127.0.0.1:9",
        "http_proxy": "http://127.0.0.1:9",
        "HTTPS_PROXY": "http://127.0.0.1:9",
        "https_proxy": "http://127.0.0.1:9",
        "ALL_PROXY": "http://127.0.0.1:9",
        "all_proxy": "http://127.0.0.1:9",
        "NO_PROXY": "",
        "no_proxy": "",
    }


def run_script(request, work: Path, python: str) -> subprocess.CompletedProcess:
    work.mkdir(parents=True, exist_ok=True)
    (work / "tmp").mkdir(exist_ok=True)
    return subprocess.run(
        [python, "-I", "-X", "utf8", "-B", str(SCRIPT)],
        input=json.dumps(request, ensure_ascii=False).encode("utf-8"), cwd=work,
        env=protocol_env(work), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        timeout=180, check=False)


def sandbox_profile(work: Path) -> str:
    root = work.resolve()
    return (
        "(version 1)\n(allow default)\n(deny file-write*)\n"
        f'(allow file-write* (subpath "{root}"))\n'
        '(allow file-write* (literal "/dev/null"))\n'
        '(allow file-write* (literal "/dev/urandom"))\n'
        '(allow file-write* (literal "/dev/random"))\n'
        '(allow file-write* (literal "/dev/tty"))\n')


def run_script_sandboxed(request, work: Path, python: str) -> subprocess.CompletedProcess:
    work.mkdir(parents=True, exist_ok=True)
    (work / "tmp").mkdir(exist_ok=True)
    return subprocess.run(
        [str(SANDBOX_EXEC), "-p", sandbox_profile(work), python, "-I", "-X", "utf8", "-B",
         str(SCRIPT)],
        input=json.dumps(request, ensure_ascii=False).encode("utf-8"), cwd=work,
        env=protocol_env(work), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        timeout=180, check=False)


def tree_state(directory: Path) -> dict:
    """Names, sizes and content hashes, so a same-size overwrite is noticed too."""

    state = {}
    for path in sorted(directory.rglob("*")):
        if path.is_file() or path.is_symlink():
            target = path.resolve()
            state[str(path.relative_to(directory))] = (
                target.stat().st_size, hashlib.sha256(target.read_bytes()).hexdigest())
    return state


def fixture_request(model_dir: Path) -> dict:
    collection = json.loads((FIXTURES / "demonstrations.json").read_text("utf-8"))
    items = [{"id": entry["demo_id"], "text": entry["case"]["request"]}
             for entry in collection["demonstrations"]]
    items.sort(key=lambda entry: entry["id"])
    return {"version": PROTOCOL, "items": items,
            "queries": [{"id": entry["id"], "text": entry["text"]} for entry in items],
            "options": {"model_dir": str(model_dir)}}


def test_a_bad_request_fails_the_process(tmp_path: Path) -> None:
    request = make_request(options={"model_dir": "/m", "unknown": "x"})
    completed = run_script(request, tmp_path / "work", os.sys.executable)
    assert completed.returncode == 1
    assert completed.stdout == b""
    first = completed.stderr.decode("utf-8").splitlines()[0]
    assert first == "RANK_FAILED OPTIONS_UNKNOWN:unknown"
    assert "Traceback" not in completed.stderr.decode("utf-8")


def test_a_newline_in_request_text_cannot_split_the_failure_line(tmp_path: Path) -> None:
    request = make_request(options={"model_dir": "/m", "bad\nforged": "x"})
    completed = run_script(request, tmp_path / "work", sys.executable)
    assert completed.returncode == 1 and completed.stdout == b""
    assert completed.stderr.decode("utf-8").splitlines() == [
        "RANK_FAILED OPTIONS_UNKNOWN:bad\\nforged"]


def test_a_missing_or_empty_model_directory_fails_the_process(tmp_path: Path) -> None:
    missing = make_request(options={"model_dir": str(tmp_path / "absent")})
    completed = run_script(missing, tmp_path / "work-missing", os.sys.executable)
    assert completed.returncode == 1 and completed.stdout == b""
    assert completed.stderr.decode("utf-8").splitlines()[0] == "RANK_FAILED MODEL_DIR_MISSING"

    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    empty = make_request(options={"model_dir": str(empty_dir)})
    completed = run_script(empty, tmp_path / "work-empty", os.sys.executable)
    assert completed.returncode == 1 and completed.stdout == b""
    assert completed.stderr.decode("utf-8").splitlines()[0] == "RANK_FAILED MODEL_DIR_EMPTY"


@requires_model
def test_the_two_demonstrations_rank_themselves_first(tmp_path: Path) -> None:
    work = tmp_path / "work"
    request = fixture_request(MODEL_DIR)
    item_ids = {item["id"] for item in request["items"]}
    before = tree_state(MODEL_DIR)
    completed = run_script(request, work, RANKER_PYTHON)
    assert completed.returncode == 0, completed.stderr.decode("utf-8")
    answer = json.loads(completed.stdout.decode("utf-8"))
    assert answer["version"] == PROTOCOL
    assert answer["backend"]["name"] == "mem0" and answer["backend"]["bm25"] is True
    assert set(answer["rankings"]) == {query["id"] for query in request["queries"]}
    entity = answer["backend"]["entities"]
    assert entity is False
    for query in request["queries"]:
        ranking = answer["rankings"][query["id"]]
        assert {entry["id"] for entry in ranking} == item_ids
        assert len(ranking) == len(item_ids)
        assert ranking[0]["id"] == query["id"]
        for entry in ranking:
            assert entry["detail"].keys() == {"semantic", "bm25"}
            assert math.isfinite(entry["score"])
            assert math.isfinite(entry["detail"]["semantic"])
            assert math.isfinite(entry["detail"]["bm25"])
        assert any(entry["detail"]["bm25"] > 0.0 for entry in ranking)
    assert tree_state(MODEL_DIR) == before
    # The model cache is byte-identical and HOME was the working directory.  This test
    # checks the inspected trees; the OS-level write confinement is checked by the
    # sandbox test below.
    assert sorted(path.name for path in tmp_path.iterdir()) == ["work"]
    assert all(work in path.parents for path in tmp_path.rglob("*") if path != work)


@requires_model
def test_the_same_request_gives_the_same_answer(tmp_path: Path) -> None:
    request = fixture_request(MODEL_DIR)
    first = run_script(request, tmp_path / "work-1", RANKER_PYTHON)
    second = run_script(request, tmp_path / "work-2", RANKER_PYTHON)
    assert first.returncode == 0 and second.returncode == 0
    assert json.loads(first.stdout.decode("utf-8")) == json.loads(second.stdout.decode("utf-8"))


@requires_model
def test_a_meaning_match_beats_an_unrelated_item(tmp_path: Path) -> None:
    items = [
        {"id": "rank-a", "text": "Size of the stored table expressed as row count."},
        {"id": "rank-b", "text": "Bake bread for thirty minutes at high heat."},
    ]
    query = "How many records does this dataset hold?"
    request = {"version": PROTOCOL, "items": items,
               "queries": [{"id": "meaning", "text": query}],
               "options": {"model_dir": str(MODEL_DIR)}}
    assert set(query.lower().split()) & set(items[0]["text"].lower().split()) == set()
    completed = run_script(request, tmp_path / "work", RANKER_PYTHON)
    assert completed.returncode == 0, completed.stderr.decode("utf-8")
    ranking = json.loads(completed.stdout.decode("utf-8"))["rankings"]["meaning"]
    assert {entry["id"] for entry in ranking} == {"rank-a", "rank-b"}
    assert ranking[0]["id"] == "rank-a"
    assert math.isfinite(ranking[0]["score"])


@requires_model
def test_semantic_on_the_fixture_is_deterministic_and_keeps_the_parts(tmp_path: Path) -> None:
    base = fixture_request(MODEL_DIR)
    semantic_request = json.loads(json.dumps(base))
    semantic_request["options"]["scoring"] = "semantic"
    hybrid_request = json.loads(json.dumps(base))
    hybrid_request["options"]["scoring"] = "hybrid"
    first = run_script(semantic_request, tmp_path / "semantic-1", RANKER_PYTHON)
    second = run_script(semantic_request, tmp_path / "semantic-2", RANKER_PYTHON)
    hybrid = run_script(hybrid_request, tmp_path / "hybrid", RANKER_PYTHON)
    for completed in (first, second, hybrid):
        assert completed.returncode == 0, completed.stderr.decode("utf-8")[-2000:]
    semantic_answer = json.loads(first.stdout.decode("utf-8"))
    assert semantic_answer == json.loads(second.stdout.decode("utf-8"))
    assert semantic_answer["backend"]["scoring"] == "semantic"
    combined_answer = json.loads(hybrid.stdout.decode("utf-8"))
    assert combined_answer["backend"]["scoring"] == "hybrid"
    for query_id, ranking in semantic_answer["rankings"].items():
        assert [entry["id"] for entry in ranking] == [
            entry["id"] for entry in combined_answer["rankings"][query_id]]
        assert ranking == sorted(ranking, key=lambda entry: (-entry["score"], entry["id"]))
        combined = {entry["id"]: entry for entry in combined_answer["rankings"][query_id]}
        for entry in ranking:
            assert entry["detail"].keys() == {"semantic", "bm25", "combined"}
            assert entry["score"] == entry["detail"]["semantic"]
            assert entry["detail"]["combined"] == combined[entry["id"]]["score"]
            assert entry["detail"]["bm25"] == combined[entry["id"]]["detail"]["bm25"]


@requires_sandbox
def test_the_sandbox_denies_a_write_outside_the_working_directory(tmp_path: Path) -> None:
    """The profile used below really blocks a write outside WORK (a control for it)."""

    work = tmp_path / "work"
    work.mkdir()
    (work / "tmp").mkdir()
    outside = tmp_path / "forbidden.txt"
    completed = subprocess.run(
        [str(SANDBOX_EXEC), "-p", sandbox_profile(work), sys.executable, "-I", "-B", "-c",
         f'open({str(outside)!r}, "w").write("x")'],
        cwd=work, env=protocol_env(work), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        timeout=60, check=False)
    assert completed.returncode != 0
    assert not outside.exists()


@requires_sandbox
@requires_model
def test_the_script_makes_no_write_attempt_outside_the_working_directory(
        tmp_path: Path) -> None:
    """Run under a profile that allows writes only under WORK; any other write fails."""

    work = tmp_path / "work"
    request = fixture_request(MODEL_DIR)
    completed = run_script_sandboxed(request, work, RANKER_PYTHON)
    assert completed.returncode == 0, completed.stderr.decode("utf-8")
    answer = json.loads(completed.stdout.decode("utf-8"))
    assert answer["backend"]["name"] == "mem0"
    assert set(answer["rankings"]) == {query["id"] for query in request["queries"]}
