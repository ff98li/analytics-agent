"""deploy/soc/stack/chain-rank-recorded.py (release chain9, the variant's V2).

The recorded file of section 4 of BRIEF-variant.md is made in these tests from stand-in
rankings; the script itself is standard library only, so the tests of the file's own
function run in the main test environment.  The end-to-end tests drive
`chain-memory.py build-pool --ranker recorded` and `open_and_choose` with a recorded
file made here, on the made-up fixture pack (tickers ZZA and ZZB).
"""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from analytics_agent.chain import memory

from chain_support import PACK_DIR, REPO, require_pack

STACK = REPO / "deploy" / "soc" / "stack"
SCRIPT = STACK / "chain-rank-recorded.py"
CHAIN_MEMORY = STACK / "chain-memory.py"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "chain9-memory"
PROTOCOL = "chain9-rank/v1"
SANDBOX_EXEC = Path("/usr/bin/sandbox-exec")


def _load_script():
    spec = importlib.util.spec_from_file_location("chain_rank_recorded", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ranker = _load_script()


# -- helpers --------------------------------------------------------------------------

def text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def request(items, queries, options) -> dict:
    return {"version": PROTOCOL,
            "items": [{"id": item_id, "text": text} for item_id, text in items],
            "queries": [{"id": query_id, "text": text} for query_id, text in queries],
            "options": options}


def recorded_payload(items, rankings, source=None,
                     version="chain9-recorded-ranking/v1") -> dict:
    """items: [(id, text)]; rankings: {query text: [entry, ...]}."""

    payload = {
        "version": version,
        "source": dict(source or {"name": "stand-in", "library": "test 1",
                                  "scoring": "semantic"}),
        "items": [{"id": item_id, "text_sha256": text_sha256(text)}
                  for item_id, text in items],
        "rankings": [],
    }
    for text in sorted(rankings, key=text_sha256):
        payload["rankings"].append({"text_sha256": text_sha256(text),
                                    "ranking": copy.deepcopy(rankings[text])})
    return payload


def write_recorded(path: Path, payload: dict) -> str:
    data = (json.dumps(payload, indent=1, sort_keys=True, ensure_ascii=False)
            + "\n").encode("utf-8")
    path.write_bytes(data)
    return hashlib.sha256(data).hexdigest()


def write_raw(path: Path, data: bytes) -> str:
    path.write_bytes(data)
    return hashlib.sha256(data).hexdigest()


BASE_ITEMS = [("ep-1", "first text"), ("ep-2", "second text")]
BASE_RANKINGS = {
    "first text": [{"id": "ep-1", "score": 0.9}, {"id": "ep-2", "score": 0.1}],
    "second text": [{"id": "ep-2", "score": 0.8}, {"id": "ep-1", "score": 0.2}],
}


def base_payload() -> dict:
    return recorded_payload(BASE_ITEMS, BASE_RANKINGS)


def base_request(tmp_path: Path, payload=None) -> dict:
    path = tmp_path / "recorded.json"
    if payload is None:
        sha = write_recorded(path, base_payload())
    elif isinstance(payload, bytes):
        sha = write_raw(path, payload)
    else:
        sha = write_recorded(path, payload)
    return request(BASE_ITEMS, [("q1", "first text"), ("q2", "second text")],
                   {"recorded": str(path), "recorded_sha256": sha})


def run_script(value, *, work: Path, python=None, env=None):
    work.mkdir(parents=True, exist_ok=True)
    data = value if isinstance(value, bytes) else json.dumps(value).encode("utf-8")
    return subprocess.run(
        [python or sys.executable, "-I", "-X", "utf8", "-B", str(SCRIPT)],
        input=data, cwd=str(work),
        env=env if env is not None else memory.ranker_environment(work),
        capture_output=True, timeout=120)


def failure(result, reason: str) -> None:
    assert result.returncode == 1, result.stderr.decode("utf-8", "replace")[-2000:]
    assert result.stdout == b""
    lines = result.stderr.decode("utf-8").splitlines()
    assert lines == ["RANK_FAILED " + reason]


def answer_of(result) -> dict:
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")[-2000:]
    return json.loads(result.stdout.decode("utf-8"))


# -- the happy path as a real process under the environment of 4.4 ---------------------

def test_the_answer_comes_from_the_recorded_ranking(tmp_path: Path) -> None:
    payload = recorded_payload(
        BASE_ITEMS,
        {"first text": [{"id": "ep-1", "score": 0.9,
                         "detail": {"semantic": 0.9, "bm25": 0.4}},
                        {"id": "ep-2", "score": 0.2}],
         "second text": [{"id": "ep-2", "score": None}, {"id": "ep-1", "score": 1.5}],
         # A recorded ranking that no query asks for is not an error.
         "unasked text": [{"id": "ep-1", "score": 5.0}, {"id": "ep-2", "score": 4.0}]})
    path = tmp_path / "recorded.json"
    sha = write_recorded(path, payload)
    work = tmp_path / "work"
    value = request(BASE_ITEMS, [("q1", "first text"), ("q2", "second text"),
                                 ("q3", "first text")],
                    {"recorded": str(path), "recorded_sha256": sha})
    result = run_script(value, work=work)
    answer = answer_of(result)
    assert answer["version"] == PROTOCOL
    assert answer["backend"] == {"name": "recorded", "recorded_sha256": sha,
                                 "source_name": "stand-in", "source_library": "test 1",
                                 "source_scoring": "semantic"}
    assert set(answer["rankings"]) == {"q1", "q2", "q3"}
    assert answer["rankings"]["q1"] == [
        {"id": "ep-1", "score": 0.9, "detail": {"semantic": 0.9, "bm25": 0.4}},
        {"id": "ep-2", "score": 0.2}]
    assert answer["rankings"]["q2"] == [{"id": "ep-2", "score": None},
                                        {"id": "ep-1", "score": 1.5}]
    # Two queries with the same text get the same ranking.
    assert answer["rankings"]["q3"] == answer["rankings"]["q1"]
    # Standard output carries the one JSON object and nothing else.
    assert result.stdout.decode("utf-8").count("\n") == 1
    assert "first text" not in result.stdout.decode("utf-8")
    assert not result.stderr.decode("utf-8").strip()


# -- every failure reason -------------------------------------------------------------

def test_recorded_missing(tmp_path: Path) -> None:
    value = request(BASE_ITEMS, [("q1", "first text")],
                    {"recorded": str(tmp_path / "absent.json"),
                     "recorded_sha256": "0" * 64})
    failure(run_script(value, work=tmp_path / "work"), "RECORDED_MISSING")


def test_recorded_missing_when_the_path_is_a_directory(tmp_path: Path) -> None:
    (tmp_path / "directory").mkdir()
    value = request(BASE_ITEMS, [("q1", "first text")],
                    {"recorded": str(tmp_path / "directory"),
                     "recorded_sha256": "0" * 64})
    failure(run_script(value, work=tmp_path / "work"), "RECORDED_MISSING")


def test_recorded_sha256(tmp_path: Path) -> None:
    path = tmp_path / "recorded.json"
    write_recorded(path, base_payload())
    value = request(BASE_ITEMS, [("q1", "first text")],
                    {"recorded": str(path), "recorded_sha256": "0" * 64})
    failure(run_script(value, work=tmp_path / "work"), "RECORDED_SHA256")


def test_recorded_json(tmp_path: Path) -> None:
    value = base_request(tmp_path, b"not json\n")
    failure(run_script(value, work=tmp_path / "work"), "RECORDED_JSON")


def test_recorded_version(tmp_path: Path) -> None:
    payload = base_payload()
    payload["version"] = "chain9-recorded-ranking/v0"
    value = base_request(tmp_path, payload)
    failure(run_script(value, work=tmp_path / "work"), "RECORDED_VERSION")


@pytest.mark.parametrize("mutate", [
    lambda payload: payload.update(extra=True),
    lambda payload: payload.pop("source"),
    lambda payload: payload["items"][0].update({"id": "ep-1", "text_sha256": "x"}),
    lambda payload: payload["items"].reverse(),
    lambda payload: payload["rankings"][0]["ranking"][0].update({"id": "ep-9"}),
    lambda payload: payload["rankings"][0]["ranking"][0].update({"score": "high"}),
    lambda payload: payload["rankings"][0]["ranking"][1].update({"detail": {"a": "b"}}),
    lambda payload: payload["rankings"][0].update({"text_sha256": "f" * 64}),
    lambda payload: payload["source"].update({"library": None}),
])
def test_recorded_shape(tmp_path: Path, mutate) -> None:
    payload = base_payload()
    mutate(payload)
    value = base_request(tmp_path, payload)
    failure(run_script(value, work=tmp_path / "work"), "RECORDED_SHAPE")


def test_items_differ_counts(tmp_path: Path) -> None:
    value = base_request(tmp_path)
    value["items"] = [{"id": "ep-1", "text": "first text"}]
    failure(run_script(value, work=tmp_path / "work"),
            "ITEMS_DIFFER missing=1 extra=0 changed=0")

    value = base_request(tmp_path)
    value["items"].append({"id": "ep-3", "text": "third text"})
    failure(run_script(value, work=tmp_path / "work"),
            "ITEMS_DIFFER missing=0 extra=1 changed=0")

    value = base_request(tmp_path)
    value["items"][1]["text"] = "another second text"
    failure(run_script(value, work=tmp_path / "work"),
            "ITEMS_DIFFER missing=0 extra=0 changed=1")


def test_items_differ_counts_together(tmp_path: Path) -> None:
    value = base_request(tmp_path)
    value["items"] = [{"id": "ep-1", "text": "changed first text"},
                      {"id": "ep-3", "text": "third text"}]
    failure(run_script(value, work=tmp_path / "work"),
            "ITEMS_DIFFER missing=1 extra=1 changed=1")


def test_a_query_text_not_recorded(tmp_path: Path) -> None:
    value = base_request(tmp_path)
    value["queries"] = [{"id": "q1", "text": "a text nobody recorded"}]
    failure(run_script(value, work=tmp_path / "work"),
            "QUERY_NOT_RECORDED query=q1")


def test_a_query_id_is_escaped_in_the_reason(tmp_path: Path) -> None:
    value = base_request(tmp_path)
    value["queries"] = [{"id": "q\nforged", "text": "a text nobody recorded"}]
    result = run_script(value, work=tmp_path / "work")
    failure(result, "QUERY_NOT_RECORDED query=q\\nforged")
    assert result.stderr.decode("utf-8").count("\n") == 1


def test_the_request_is_checked_first(tmp_path: Path) -> None:
    value = base_request(tmp_path)
    value["version"] = "chain9-rank/v0"
    failure(run_script(value, work=tmp_path / "work"), "REQUEST_VERSION")
    value = base_request(tmp_path)
    value["items"].reverse()
    failure(run_script(value, work=tmp_path / "work"), "ITEM_ORDER")
    value = base_request(tmp_path)
    value["options"] = {}
    failure(run_script(value, work=tmp_path / "work"), "OPTIONS_RECORDED")
    value = base_request(tmp_path)
    value["options"]["recorded_sha256"] = "not-a-hash"
    failure(run_script(value, work=tmp_path / "work"),
            "OPTIONS_RECORDED_SHA256")
    value = base_request(tmp_path)
    value["options"]["other"] = "x"
    failure(run_script(value, work=tmp_path / "work"), "OPTIONS_UNKNOWN:other")
    failure(run_script(b"{", work=tmp_path / "work"), "REQUEST_JSON")


def test_a_relative_recorded_path_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "recorded.json"
    sha = write_recorded(path, base_payload())
    work = tmp_path / "work"
    work.mkdir()
    (work / "recorded.json").write_bytes(path.read_bytes())
    value = request(BASE_ITEMS, [("q1", "first text")],
                    {"recorded": "recorded.json", "recorded_sha256": sha})
    failure(run_script(value, work=work), "OPTIONS_RECORDED")


def test_duplicate_item_ids_are_refused(tmp_path: Path) -> None:
    value = base_request(tmp_path)
    value["items"] = [{"id": "ep-1", "text": "first text"},
                      {"id": "ep-1", "text": "second text"}]
    failure(run_script(value, work=tmp_path / "work"), "ITEM_DUPLICATE")


def test_duplicate_query_ids_are_refused(tmp_path: Path) -> None:
    value = base_request(tmp_path)
    value["queries"].append({"id": "q1", "text": "second text"})
    failure(run_script(value, work=tmp_path / "work"), "QUERY_DUPLICATE")


def test_a_duplicate_recorded_text_hash_is_a_shape_failure(tmp_path: Path) -> None:
    payload = base_payload()
    payload["rankings"].append({"text_sha256": payload["rankings"][0]["text_sha256"],
                                "ranking": payload["rankings"][0]["ranking"]})
    value = base_request(tmp_path, payload)
    failure(run_script(value, work=tmp_path / "work"), "RECORDED_SHAPE")


@pytest.mark.parametrize("mutate", [
    lambda payload: payload["rankings"][0]["ranking"][0].update({"score": 10 ** 400}),
    lambda payload: payload["rankings"][0]["ranking"][0].update(
        {"detail": {"semantic": 10 ** 400}}),
    lambda payload: payload["source"].update({"numpy": 10 ** 400}),
])
def test_an_oversized_number_is_a_shape_failure(tmp_path: Path, mutate) -> None:
    payload = base_payload()
    mutate(payload)
    value = base_request(tmp_path, payload)
    failure(run_script(value, work=tmp_path / "work"), "RECORDED_SHAPE")


def test_the_eight_detail_keys_boundary(tmp_path: Path) -> None:
    eight = {f"k{index}": float(index) for index in range(8)}
    payload = base_payload()
    for entry in payload["rankings"]:
        entry["ranking"][0]["detail"] = dict(eight)
    value = base_request(tmp_path, payload)
    answer = answer_of(run_script(value, work=tmp_path / "work"))
    detail = answer["rankings"]["q1"][0]["detail"]
    assert detail == eight
    nine = dict(eight, k8=8.0)
    payload = base_payload()
    payload["rankings"][0]["ranking"][0]["detail"] = nine
    value = base_request(tmp_path, payload)
    failure(run_script(value, work=tmp_path / "work"), "RECORDED_SHAPE")


# -- nothing is written anywhere -------------------------------------------------------

SANDBOX_PROFILE = """(version 1)
(allow default)
(deny file-write*)
(allow file-write* (subpath "{work}"))
"""


def run_under_sandbox(profile: Path, argv: list[str], *, work: Path, stdin: bytes):
    return subprocess.run([str(SANDBOX_EXEC), "-f", str(profile), *argv],
                          input=stdin, cwd=str(work), env=memory.ranker_environment(work),
                          capture_output=True, timeout=120)


@pytest.mark.skipif(sys.platform != "darwin" or not SANDBOX_EXEC.is_file(),
                    reason="sandbox-exec is not available on this platform")
def test_a_run_writes_nothing_outside_the_working_directory(tmp_path: Path) -> None:
    value = base_request(tmp_path)
    recorded_file = tmp_path / "recorded.json"
    before = recorded_file.read_bytes()
    work = tmp_path / "work"
    work.mkdir()
    profile = tmp_path / "recorded.sb"
    profile.write_text(SANDBOX_PROFILE.format(work=os.path.realpath(work)), "utf-8")
    result = run_under_sandbox(
        profile, [sys.executable, "-I", "-X", "utf8", "-B", str(SCRIPT)],
        work=work, stdin=json.dumps(value).encode("utf-8"))
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")[-2000:]
    assert sorted(str(path.relative_to(work)) for path in work.rglob("*")) == []
    assert recorded_file.read_bytes() == before
    # The profile itself: a write outside the working directory is denied.
    outside = tmp_path / "outside"
    outside.mkdir()
    denied = run_under_sandbox(
        profile, [sys.executable, "-c",
                  f'open({str(outside / "written")!r}, "w").write("x")'],
        work=work, stdin=b"")
    assert denied.returncode != 0 and not (outside / "written").exists()


# -- end to end through chain-memory.py build-pool and open_and_choose ------------------

def fixture_collection() -> dict:
    return json.loads((FIXTURES / "demonstrations.json").read_text("utf-8"))


def write_collection(directory: Path, collection: dict) -> tuple[Path, Path]:
    directory.mkdir(parents=True, exist_ok=True)
    data = directory / "demonstrations.json"
    data.write_text(json.dumps(collection, indent=2, ensure_ascii=False) + "\n", "utf-8")
    freeze = directory / "FREEZE.txt"
    freeze.write_text(hashlib.sha256(data.read_bytes()).hexdigest() + "  demonstrations.json\n",
                      "utf-8")
    return data, freeze


def scopes_of(collection: dict, pack) -> list[str]:
    demo_cases = [memory.GenerationInput.model_validate(entry["case"])
                  for entry in collection["demonstrations"]]
    return sorted({memory.privacy_scope(case) for case in demo_cases}
                  | {memory.privacy_scope(case) for case in pack.dev_cases})


def run_build_pool(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    env.pop("PYTHONPATH", None)
    return subprocess.run([sys.executable, str(CHAIN_MEMORY), "build-pool",
                           "--agent-src", str(REPO / "src"), *args],
                          capture_output=True, text=True, env=env, cwd=str(cwd))


def make_stand_in_recorded(tmp_path: Path, collection: dict, case_id: str) -> tuple[
        Path, str, dict, str]:
    """A recorded file for the fixture pool; one dev request gets the other demo first."""

    pack = memory.load_pack(PACK_DIR)
    data, freeze = write_collection(tmp_path / "base-data", collection)
    base_store = tmp_path / "base.sqlite"
    ok, record, lines = memory.build_store(data, freeze, PACK_DIR, base_store, 2)
    assert ok, lines
    scopes = scopes_of(collection, pack)
    assert len(scopes) == 1
    eligible = memory.eligible_episodes(base_store, context=pack.context, scope=scopes[0])
    items = [(episode.episode_id, episode.retrieval_text) for episode in eligible]
    demos = {entry["demo_id"]: memory.GenerationInput.model_validate(entry["case"])
             for entry in collection["demonstrations"]}
    case = pack.cases[case_id]
    own = memory.open_and_choose(base_store, context=pack.context, pack_cases=pack.cases,
                                 pack_dir=PACK_DIR, cases_by_trajectory={"t1": case})
    own_demo = own.choices["t1"].demonstration.demo_id
    other = next(item_id for item_id, _text in items if item_id != own_demo)
    rankings: dict[str, list[dict]] = {}
    for demo_id, demo_case in demos.items():
        rankings[demo_case.request] = [{"id": demo_id, "score": 2.0},
                                       {"id": other if other != demo_id else own_demo,
                                        "score": 1.0}]
    for dev_case in pack.dev_cases:
        if dev_case.case_id == case_id:
            rankings[dev_case.request] = [{"id": other, "score": 3.0},
                                          {"id": own_demo, "score": 1.0}]
        else:
            rankings[dev_case.request] = [{"id": own_demo, "score": 2.0},
                                          {"id": other, "score": 1.0}]
    path = tmp_path / "recorded.json"
    sha = write_recorded(path, recorded_payload(items, rankings))
    return path, sha, {"own": own_demo, "other": other}, "the dev case request"


def ranker_args(path: Path, sha: str, workdir: Path) -> list[str]:
    return ["--ranker", "recorded", "--ranker-python", sys.executable,
            "--ranker-script", str(SCRIPT), "--ranker-workdir", str(workdir),
            "--ranker-option", "recorded=" + str(path),
            "--ranker-option", "recorded_sha256=" + sha]


def test_build_pool_with_the_recorded_ranker_and_open_and_choose(tmp_path: Path) -> None:
    require_pack()
    collection = fixture_collection()
    pack = memory.load_pack(PACK_DIR)
    case = pack.dev_cases[0]
    path, sha, demos, _label = make_stand_in_recorded(tmp_path, collection, case.case_id)
    data, freeze = write_collection(tmp_path / "data", collection)
    store, record = tmp_path / "pool.sqlite", tmp_path / "pool.json"
    result = run_build_pool("--pack-dir", str(PACK_DIR), "--demonstrations", str(data),
                            "--freeze", str(freeze), "--store", str(store),
                            "--record", str(record), "--expect", "2",
                            *ranker_args(path, sha, tmp_path / "build-ranker"), cwd=tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    written = json.loads(record.read_text("utf-8"))
    assert written["ok"] is True
    (call,) = written["ranker"]["calls"]
    assert (call["status"], call["reason"], call["items"], call["queries"]) == (
        "ok", None, 2, 6)
    assert call["backend"]["name"] == "recorded"
    assert call["backend"]["recorded_sha256"] == sha
    assert written["self_retrieval"] == {entry["demo_id"]: 1
                                         for entry in collection["demonstrations"]}
    self_lines = [line for line in result.stdout.splitlines()
                  if line.startswith("MEMORY_STORE_SELF ")]
    assert len(self_lines) == 2 and all("rank=1 score=2.000" in line for line in self_lines)

    cases = {"t1": case}
    spec = memory.RankerSpec("recorded", sys.executable, str(SCRIPT),
                             {"recorded": str(path), "recorded_sha256": sha},
                             str(tmp_path / "choose-ranker"))
    recorded_start = memory.open_and_choose(
        store, context=pack.context, pack_cases=pack.cases, pack_dir=PACK_DIR,
        cases_by_trajectory=cases, ranker=spec)
    choice = recorded_start.choices["t1"]
    assert choice.status == "chosen"
    assert choice.demonstration.demo_id == demos["other"]
    assert choice.score == 3.0
    assert recorded_start.ranker["name"] == "recorded"
    plain = memory.open_and_choose(store, context=pack.context, pack_cases=pack.cases,
                                   pack_dir=PACK_DIR, cases_by_trajectory=cases)
    assert plain.choices["t1"].demonstration.demo_id == demos["own"]
    assert plain.choices["t1"].demonstration.demo_id != demos["other"]


def test_a_pool_with_one_changed_demonstration_ends_as_ranker_failed(tmp_path: Path) -> None:
    require_pack()
    collection = fixture_collection()
    pack = memory.load_pack(PACK_DIR)
    case = pack.dev_cases[0]
    path, sha, _demos, _label = make_stand_in_recorded(tmp_path, collection, case.case_id)
    changed = copy.deepcopy(collection)
    first = changed["demonstrations"][0]
    first["case"]["request"] = first["case"]["request"] + " Changed demonstration request."
    data, freeze = write_collection(tmp_path / "changed-data", changed)
    store, record = tmp_path / "changed.sqlite", tmp_path / "changed.json"
    ranker_work = tmp_path / "changed-ranker"
    result = run_build_pool("--pack-dir", str(PACK_DIR), "--demonstrations", str(data),
                            "--freeze", str(freeze), "--store", str(store),
                            "--record", str(record), "--expect", "2",
                            *ranker_args(path, sha, ranker_work), cwd=tmp_path)
    assert result.returncode != 0
    written = json.loads(record.read_text("utf-8"))
    assert written["ok"] is False
    assert written["reason"] == "RANKER_FAILED:EXIT_1"
    (call,) = written["ranker"]["calls"]
    assert (call["status"], call["reason"]) == ("failed", "EXIT_1")
    stderr = (ranker_work / "ranker-1.stderr").read_text("utf-8")
    assert stderr.splitlines()[0].startswith("RANK_FAILED ITEMS_DIFFER")
    assert not store.exists()
