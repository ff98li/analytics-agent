"""deploy/soc/stack/chain-memory.py (release chain9) as a subprocess: build-pool
on the made-up fixture (tickers ZZA and ZZB) and archive on Engine-made records
and on a copy of release chain7's adapter records."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from analytics_agent.chain.adapter import Engine, Pack, ScriptedReplies, Trajectory
from analytics_agent.chain.memory import open_and_choose
from analytics_agent.learning import MemoryQuery, SQLiteMemoryStore

from chain_support import PACK_DIR, REPO, require_pack, scripted_steps

SCRIPT = REPO / "deploy" / "soc" / "stack" / "chain-memory.py"
FIXTURES = REPO / "tests" / "fixtures" / "chain9-memory"
def _chain7_records() -> Path:
    """Release chain7's collected chain directory: CHAIN9_CHAIN7_RECORDS, else the
    one job directory under the task's release-chain7/collected (found by glob, so
    no job's node is named here)."""

    override = os.environ.get("CHAIN9_CHAIN7_RECORDS")
    if override:
        return Path(override)
    collected = (REPO.parent / ".agent-workflow" / "tasks" / "20260924-four-case-product-test"
                 / "release-chain7" / "collected")
    found = sorted(collected.glob("job-*/stack-logs-*/chain"))
    return found[0] if len(found) == 1 else collected / "no-single-job"


CHAIN7 = _chain7_records()
CHAIN7_IDS = [f"{name}-s{seed}" for seed in (0, 1) for name in (
    "f2-single-aapl", "f2-pair-aapl-nvda", "f1-news-lite", "f3-income-news-lite")]


def run(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    env.pop("PYTHONPATH", None)  # --agent-src alone must be enough
    return subprocess.run([sys.executable, str(SCRIPT), *args, "--agent-src", str(REPO / "src")],
                          capture_output=True, text=True, env=env, cwd=str(cwd))


def lines(result: subprocess.CompletedProcess, prefix: str) -> list[str]:
    return [line for line in result.stdout.splitlines() if line.startswith(prefix)]


def collection_files(directory: Path, collection: dict) -> tuple[Path, Path]:
    directory.mkdir(parents=True, exist_ok=True)
    data = directory / "demonstrations.json"
    data.write_text(json.dumps(collection, indent=2, ensure_ascii=False) + "\n", "utf-8")
    freeze = directory / "FREEZE.txt"
    freeze.write_text(hashlib.sha256(data.read_bytes()).hexdigest() + "  demonstrations.json\n",
                      "utf-8")
    return data, freeze


def build_pool(directory: Path, collection: dict | None = None, *, freeze: Path | None = None,
               expect: str = "2") -> tuple[subprocess.CompletedProcess, Path, Path]:
    if collection is None:
        collection = json.loads((FIXTURES / "demonstrations.json").read_text("utf-8"))
    data, own_freeze = collection_files(directory, collection)
    store, record = directory / "pool.sqlite", directory / "pool.json"
    result = run("build-pool", "--pack-dir", str(PACK_DIR), "--demonstrations", str(data),
                 "--freeze", str(freeze or own_freeze), "--store", str(store),
                 "--record", str(record), "--expect", expect, cwd=directory)
    return result, store, record


def test_build_pool_on_the_fixture(tmp_path: Path) -> None:
    require_pack()
    result, store, record = build_pool(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert len(lines(result, "MEMORY_STORE_START ")) == 1
    assert len(lines(result, "MEMORY_STORE_DEMO ")) == 2
    assert lines(result, "MEMORY_STORE_SELF ") == [
        "MEMORY_STORE_SELF demo-v01-zza-july-swing rank=1 score=1.000",
        "MEMORY_STORE_SELF demo-v01-zzb-pair-bars rank=1 score=1.000"]
    assert len(lines(result, "MEMORY_STORE_DEV ")) == 4
    (ok,) = lines(result, "MEMORY_STORE_OK ")
    assert ok.startswith("MEMORY_STORE_OK episodes=2 eligible=2 dev_eligible=0 episodes_sha256=")
    written = json.loads(record.read_text("utf-8"))
    assert written["ok"] is True and written["freeze_match"] is True
    assert written["episode_ids"] == ["demo-v01-zza-july-swing", "demo-v01-zzb-pair-bars"]
    assert written["episodes_sha256"] == written["content_sha256"]
    assert written["store_sha256"] == hashlib.sha256(store.read_bytes()).hexdigest()
    assert set(written["dev_queries"]) == {
        "dev-v02-f2-single-aapl", "dev-v02-f2-pair-aapl-nvda", "dev-v02-f1-news-lite",
        "dev-v02-f3-income-news-lite"}
    assert oct(store.stat().st_mode & 0o777) == "0o600"
    assert not (tmp_path / "pool.sqlite.tmp").exists()

    # The content hash depends on the content, not on the file: a second build agrees.
    again, _store, record2 = build_pool(tmp_path / "again")
    assert again.returncode == 0
    assert json.loads(record2.read_text("utf-8"))["episodes_sha256"] == written["episodes_sha256"]


BAD = json.loads((FIXTURES / "demonstrations-bad.json").read_text("utf-8"))["cases"]


@pytest.mark.parametrize("case", BAD, ids=[c["name"] for c in BAD])
def test_build_pool_failures(tmp_path: Path, case: dict) -> None:
    require_pack()
    collection = json.loads((FIXTURES / "demonstrations.json").read_text("utf-8"))
    if "entry" in case:
        collection["demonstrations"][0] = case["entry"]
    collection.update(case.get("top") or {})
    result, store, record = build_pool(tmp_path, collection)
    assert result.returncode == 1, result.stdout + result.stderr
    (fail,) = lines(result, "MEMORY_STORE_FAIL ")
    assert fail.split()[1] == case["expect"], fail
    for code in case.get("codes", []):
        assert code in fail.split()[3].split(","), fail
    assert json.loads(record.read_text("utf-8"))["ok"] is False
    assert not store.exists() and not (tmp_path / "pool.sqlite.tmp").exists()


def test_build_pool_refuses_a_development_symbol(tmp_path: Path) -> None:
    """Leak rule L1; the symbol is read from the pack here, so the fixtures hold
    the made-up tickers only."""

    pack = require_pack()
    symbol = next(entry.binding.values[0] for case_id, case in pack.cases.items()
                  if case_id.startswith("dev-v02-") for entry in case.allowed_inputs
                  if entry.name == "symbols")
    collection = json.loads((FIXTURES / "demonstrations.json").read_text("utf-8"))
    need = collection["demonstrations"][0]["case"]["output_needs"][1]
    need["description"] += f" As for {symbol}."
    result, store, record = build_pool(tmp_path, collection)
    assert result.returncode == 1
    (fail,) = lines(result, "MEMORY_STORE_FAIL ")
    assert fail == f"MEMORY_STORE_FAIL LEAK demo-v01-zza-july-swing L1:output_needs:{symbol}"
    assert not store.exists() and json.loads(record.read_text("utf-8"))["ok"] is False


def test_build_pool_refuses_an_existing_store_and_a_wrong_freeze(tmp_path: Path) -> None:
    require_pack()
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "pool.sqlite").write_bytes(b"someone else's file")
    result, store, record = build_pool(tmp_path / "a")
    assert result.returncode == 1 and lines(result, "MEMORY_STORE_FAIL ") == [
        "MEMORY_STORE_FAIL STORE_EXISTS"]
    assert store.read_bytes() == b"someone else's file"

    wrong = tmp_path / "FREEZE-wrong.txt"
    wrong.write_text("0" * 64 + "  demonstrations.json\n", "utf-8")
    result, store, record = build_pool(tmp_path / "b", freeze=wrong)
    assert result.returncode == 1 and lines(result, "MEMORY_STORE_FAIL ") == [
        "MEMORY_STORE_FAIL FREEZE_MISMATCH"]
    assert json.loads(record.read_text("utf-8"))["freeze_match"] is False
    assert not store.exists()

    result, _store, _record = build_pool(tmp_path / "c", expect="4")
    assert result.returncode == 1 and lines(result, "MEMORY_STORE_FAIL ") == [
        "MEMORY_STORE_FAIL COUNT 2"]
    bad_args = run("build-pool", "--pack-dir", str(PACK_DIR), cwd=tmp_path)
    assert bad_args.returncode == 2


# -- archive -------------------------------------------------------------------------

OBSERVATION = 'rows=1\nfirst_open: n=1\npreview=[{"symbol": "AAPL"}]'


def body(nodes: list[str], observation: str | None = None) -> dict:
    system = ("planner\n\nAVAILABLE NODES (existing, immutable, reference by id):\n"
              + ", ".join(["Symbols", *nodes]))
    user = ("Emit the first subgraph." if observation is None else
            "Here is the observation from the last round. Next.\n\n" + observation)
    return {"model": "m", "messages": [{"role": "system", "content": system},
                                        {"role": "user", "content": user}]}


def memory_on_run(tmp_path: Path) -> tuple[Path, Path]:
    """A run directory with Engine-made memory-on records of two scripted
    trajectories, and a third planned trajectory that never started."""

    pack = Pack.load(PACK_DIR)
    pool_dir = tmp_path / "pool"
    result, store, _record = build_pool(pool_dir)
    assert result.returncode == 0
    run_dir = tmp_path / "run"
    adapter_dir = run_dir / "adapter"
    adapter_dir.mkdir(parents=True)
    case = pack.cases["chain-scripted-aapl-feb"]
    plan = [{"id": f"zz-{n}", "case_id": case.case_id, "seed": n, "mode": "model"}
            for n in (1, 2, 3)]
    (run_dir / "plan-model.json").write_text(json.dumps({"trajectories": plan}), "utf-8")
    start = open_and_choose(store, context=pack.context, pack_cases=pack.cases,
                            pack_dir=PACK_DIR,
                            cases_by_trajectory={p["id"]: case for p in plan[:2]})
    trajectories = {p["id"]: Trajectory(p["id"], case, p["seed"], "model",
                                        ScriptedReplies(scripted_steps())) for p in plan[:2]}
    engine = Engine(pack, trajectories, adapter_dir, memory_mode="on",
                    memory_choices=dict(start.choices))
    for tid in trajectories:
        for request in (body([]), body(["s1_feb_ohlc"], OBSERVATION),
                        body(["s1_feb_ohlc", "s2_r1", "s2_r2"], "rows=4\npreview=[]")):
            engine.handle(tid, request, json.dumps(request).encode("utf-8"))
    return run_dir, store


def archive(run_dir: Path, store: Path, out: Path, *extra: str, arm: str = "on"):
    out.mkdir(parents=True, exist_ok=True)
    return run("archive", "--arm", arm, "--run-dir", str(run_dir), "--pack-dir", str(PACK_DIR),
               "--store", str(store), "--export", str(out / "episodes.jsonl"),
               "--record", str(out / "archive.json"), "--run-label", "test-run", *extra, cwd=out)


def test_archive_on_memory_on_records(tmp_path: Path) -> None:
    require_pack()
    run_dir, pool_store = memory_on_run(tmp_path)
    episodes = tmp_path / "episodes.sqlite"
    stamp = "2026-11-14T12:00:00+08:00"
    first = archive(run_dir, episodes, tmp_path / "a1", "--created-at", stamp)
    assert first.returncode == 0, first.stdout + first.stderr
    assert lines(first, "MEMORY_EPISODE_WRITTEN ") == [
        "MEMORY_EPISODE_WRITTEN zz-1 chain9/test-run/on/zz-1 steps=2 stop=final",
        "MEMORY_EPISODE_WRITTEN zz-2 chain9/test-run/on/zz-2 steps=2 stop=final"]
    assert lines(first, "MEMORY_EPISODE_SKIPPED ") == ["MEMORY_EPISODE_SKIPPED zz-3 not_started"]
    (done,) = lines(first, "MEMORY_EPISODES_DONE ")
    assert done.startswith("MEMORY_EPISODES_DONE arm=on planned=3 written=2 same=0 different=0 "
                           "skipped=1 store_episodes=2 episodes_sha256=")
    record = json.loads((tmp_path / "a1" / "archive.json").read_text("utf-8"))
    assert record["ok"] is True and record["skipped"] == {"zz-3": "not_started"}
    exported = [json.loads(line) for line in
                (tmp_path / "a1" / "episodes.jsonl").read_text("utf-8").splitlines()]
    assert [e["episode_id"] for e in exported] == ["chain9/test-run/on/zz-1",
                                                   "chain9/test-run/on/zz-2"]
    for episode in exported:
        assert (episode["split"], episode["retrieval_eligible"]) == ("dev", False)
        assert episode["created_at"] == stamp
        attributes = episode["attributes"]
        assert attributes["kind"] == "chain-run-episode" and attributes["arm"] == "on"
        assert attributes["memory"]["status"] == "chosen"
        assert attributes["reached_final_step"] is True
        assert [s["memory"]["status"] for s in attributes["steps"]] == ["used", "used"]
        assert attributes["steps"][0]["accepted_plan"] == scripted_steps()[0]
        assert attributes["steps"][0]["observed_rows"] == 1

    again = archive(run_dir, episodes, tmp_path / "a2", "--created-at", stamp)
    assert again.returncode == 0
    assert lines(again, "MEMORY_EPISODE_SAME ") == [
        "MEMORY_EPISODE_SAME zz-1 chain9/test-run/on/zz-1",
        "MEMORY_EPISODE_SAME zz-2 chain9/test-run/on/zz-2"]
    other = archive(run_dir, episodes, tmp_path / "a3", "--created-at", "2026-11-15T00:00:00+00:00")
    assert other.returncode == 1 and len(lines(other, "MEMORY_EPISODE_DIFFERENT ")) == 2

    # The pool is never written: a store holding a train episode is refused.
    before = pool_store.read_bytes()
    refused = archive(run_dir, pool_store, tmp_path / "a4", "--created-at", stamp)
    assert refused.returncode == 2 and "POOL_STORE" in refused.stdout
    assert pool_store.read_bytes() == before

    # A broken record is skipped with its reason.
    (run_dir / "adapter" / "zz-2" / "call-002.json").unlink()
    gap = archive(run_dir, tmp_path / "episodes-gap.sqlite", tmp_path / "a5",
                  "--created-at", stamp)
    assert gap.returncode == 1
    assert "MEMORY_EPISODE_SKIPPED zz-2 call_gap" in gap.stdout.splitlines()

    # No run episode is ever returned by retrieve, even for its own request.
    pack = require_pack()
    with SQLiteMemoryStore(episodes) as opened:
        assert opened.retrieve(MemoryQuery(
            query_text=pack.cases["chain-scripted-aapl-feb"].request, tenant_id="cp5105-chain",
            privacy_scope="privacy-v0.2:LOCAL_TRUSTED", catalog_version="finance-chain-dev-v01",
            disposition="generate", limit=100)) == []


def test_archive_needs_real_stamps_without_created_at(tmp_path: Path) -> None:
    require_pack()
    run_dir, _pool = memory_on_run(tmp_path)  # the Engine's clock wrote real stamps
    result = archive(run_dir, tmp_path / "e.sqlite", tmp_path / "out")
    assert result.returncode == 0 and len(lines(result, "MEMORY_EPISODE_WRITTEN ")) == 2
    for name in ("zz-1", "zz-2"):
        path = run_dir / "adapter" / name / "call-003.json"
        call = json.loads(path.read_text("utf-8"))
        call["received_at"] = "-"
        path.write_text(json.dumps(call), "utf-8")
    result = archive(run_dir, tmp_path / "e2.sqlite", tmp_path / "out2")
    assert result.returncode == 1
    assert lines(result, "MEMORY_EPISODE_SKIPPED ") == [
        "MEMORY_EPISODE_SKIPPED zz-1 bad_timestamp", "MEMORY_EPISODE_SKIPPED zz-2 bad_timestamp",
        "MEMORY_EPISODE_SKIPPED zz-3 not_started"]


def test_archive_on_a_copy_of_chain7s_records(tmp_path: Path) -> None:
    """Release chain7 (job 1136172): one dev, non-eligible episode for each of
    the eight model trajectories plan-model.json names; a second run is SAME;
    a store that also holds the demonstrations never returns a run episode."""

    require_pack()
    if not (CHAIN7 / "plan-model.json").exists():
        pytest.skip(f"chain7 records not found at {CHAIN7}")
    run_dir = tmp_path / "chain7-copy"
    run_dir.mkdir()
    shutil.copy2(CHAIN7 / "plan-model.json", run_dir / "plan-model.json")
    shutil.copytree(CHAIN7 / "adapter", run_dir / "adapter")
    store = tmp_path / "episodes-off.sqlite"
    first = archive(run_dir, store, tmp_path / "a1", arm="off")
    assert first.returncode == 0, first.stdout + first.stderr
    written = lines(first, "MEMORY_EPISODE_WRITTEN ")
    assert [line.split()[1] for line in written] == CHAIN7_IDS
    assert all(line.split()[2] == f"chain9/test-run/off/{line.split()[1]}" for line in written)
    assert "scripted" not in first.stdout
    exported = [json.loads(line) for line in
                (tmp_path / "a1" / "episodes.jsonl").read_text("utf-8").splitlines()]
    assert len(exported) == 8
    assert {(e["split"], e["retrieval_eligible"]) for e in exported} == {("dev", False)}
    assert all(e["attributes"]["memory"] is None for e in exported)
    finals = sum(e["attributes"]["reached_final_step"] for e in exported)
    assert finals == 2

    again = archive(run_dir, store, tmp_path / "a2", arm="off")
    assert again.returncode == 0
    assert len(lines(again, "MEMORY_EPISODE_SAME ")) == 8
    assert json.loads((tmp_path / "a2" / "archive.json").read_text("utf-8"))["episodes_sha256"] \
        == json.loads((tmp_path / "a1" / "archive.json").read_text("utf-8"))["episodes_sha256"]

    # Add the made-up demonstrations to that store: every development request
    # retrieves demonstrations only, never one of its own run episodes.
    pool_dir = tmp_path / "pool"
    result, pool_store, _record = build_pool(pool_dir)
    assert result.returncode == 0
    with SQLiteMemoryStore(pool_store) as source, SQLiteMemoryStore(store) as target:
        pack = require_pack()
        for demo_id in ("demo-v01-zza-july-swing", "demo-v01-zzb-pair-bars"):
            target.append_episode(source.get_episode(
                demo_id, tenant_id="cp5105-chain", privacy_scope="privacy-v0.2:LOCAL_TRUSTED",
                catalog_version=pack.context.context_id))
    dev = {case_id: case for case_id, case in pack.cases.items() if case_id.startswith("dev-v02-")}
    start = open_and_choose(store, context=pack.context, pack_cases=pack.cases,
                            pack_dir=PACK_DIR, cases_by_trajectory=dev)
    assert start.episodes_in_scope == 10
    for choice in start.choices.values():
        named = [entry[0] for entry in choice.ranking] + [entry[0] for entry in choice.filtered]
        assert named and all(name.startswith("demo-v01-") for name in named)
        assert choice.status == "chosen" and choice.demonstration.demo_id.startswith("demo-v01-")


def test_archive_with_a_summary(tmp_path: Path) -> None:
    require_pack()
    run_dir, _pool = memory_on_run(tmp_path)
    summary = tmp_path / "summary.json"
    summary.write_text(json.dumps({"trajectories": [
        {"trajectory_id": "zz-1", "outcome": "final", "parent_status": "completed",
         "failed_child": None, "rows": {"s1_feb_ohlc": 1}}]}), "utf-8")
    stamp = "2026-11-14T12:00:00+08:00"
    result = archive(run_dir, tmp_path / "e.sqlite", tmp_path / "a", "--summary", str(summary),
                     "--created-at", stamp)
    assert result.returncode == 0, result.stdout
    record = json.loads((tmp_path / "a" / "archive.json").read_text("utf-8"))
    assert record["summary"] == "read"
    exported = {json.loads(line)["attributes"]["trajectory_id"]: json.loads(line)["attributes"]
                for line in (tmp_path / "a" / "episodes.jsonl").read_text("utf-8").splitlines()}
    assert exported["zz-1"]["summary"] == {"outcome": "final", "parent_status": "completed",
                                           "failed_child": None}
    assert exported["zz-2"]["summary"] is None

    # The job archives before chain-summary.py runs: a missing summary is no failure.
    result = archive(run_dir, tmp_path / "e2.sqlite", tmp_path / "b", "--summary",
                     str(tmp_path / "absent.json"), "--created-at", stamp)
    assert result.returncode == 0 and len(lines(result, "MEMORY_EPISODE_WRITTEN ")) == 2
    record = json.loads((tmp_path / "b" / "archive.json").read_text("utf-8"))
    assert record["summary"] == "missing" and record["ok"] is True
    exported = [json.loads(line) for line in
                (tmp_path / "b" / "episodes.jsonl").read_text("utf-8").splitlines()]
    assert all(e["attributes"]["summary"] is None for e in exported)


# -- the ranking process on build-pool's command line (release chain9, line L) -----

RANKER_FIXTURE = FIXTURES / "fake-ranker.py"
SELF_SCORES = ("scores=demo-v01-zza-july-swing:demo-v01-zza-july-swing:1.0,"
               "demo-v01-zzb-pair-bars:demo-v01-zzb-pair-bars:1.0")


def with_ranker(tmp_path: Path, *options: str) -> list[str]:
    args = ["--ranker", "fake", "--ranker-python", sys.executable,
            "--ranker-script", str(RANKER_FIXTURE),
            "--ranker-workdir", str(tmp_path / "ranker")]
    for option in options:
        args += ["--ranker-option", option]
    return args


def build_pool_with(tmp_path: Path, *extra: str) -> tuple[subprocess.CompletedProcess, Path, Path]:
    collection = json.loads((FIXTURES / "demonstrations.json").read_text("utf-8"))
    data, freeze = collection_files(tmp_path, collection)
    store, record = tmp_path / "pool.sqlite", tmp_path / "pool.json"
    result = run("build-pool", "--pack-dir", str(PACK_DIR), "--demonstrations", str(data),
                 "--freeze", str(freeze), "--store", str(store), "--record", str(record),
                 "--expect", "2", *extra, cwd=tmp_path)
    return result, store, record


def test_build_pool_with_a_ranker(tmp_path: Path) -> None:
    require_pack()
    result, store, record = build_pool_with(tmp_path, *with_ranker(tmp_path, SELF_SCORES))
    assert result.returncode == 0, result.stdout + result.stderr
    assert lines(result, "MEMORY_STORE_SELF ") == [
        "MEMORY_STORE_SELF demo-v01-zza-july-swing rank=1 score=1.000",
        "MEMORY_STORE_SELF demo-v01-zzb-pair-bars rank=1 score=1.000"]
    written = json.loads(record.read_text("utf-8"))
    ranker_record = written["ranker"]
    (call,) = ranker_record["calls"]
    assert (call["status"], call["reason"], call["items"], call["queries"]) == (
        "ok", None, 2, 6)
    assert call["backend"]["name"] == "fake"
    assert written["self_retrieval"] == {"demo-v01-zza-july-swing": 1,
                                        "demo-v01-zzb-pair-bars": 1}
    assert all(value["matched"] is None and value["union"] is None
               for value in written["dev_queries"].values())
    assert len(lines(result, "MEMORY_STORE_DEV ")) == 4
    assert store.exists()


def test_build_pool_without_a_ranker_has_no_ranker_key(tmp_path: Path) -> None:
    require_pack()
    result, _store, record = build_pool_with(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ranker" not in json.loads(record.read_text("utf-8"))


def test_build_pool_with_a_failing_ranker(tmp_path: Path) -> None:
    require_pack()
    result, store, record = build_pool_with(tmp_path, *with_ranker(tmp_path, "mode=exit3"))
    assert result.returncode == 1, result.stdout + result.stderr
    assert lines(result, "MEMORY_STORE_FAIL ") == ["MEMORY_STORE_FAIL RANKER_FAILED:EXIT_3"]
    written = json.loads(record.read_text("utf-8"))
    assert written["ok"] is False
    assert written["ranker"]["calls"][0]["status"] == "failed"
    assert not store.exists()


@pytest.mark.parametrize("extra", [
    ["--ranker", "fake"],
    ["--ranker-python", sys.executable],
    ["--ranker", "fake", "--ranker-python", sys.executable],
    ["--ranker-option", "mode=ok"],
], ids=["name-only", "python-only", "two-of-four", "option-only"])
def test_build_pool_ranker_arguments_are_all_or_none(tmp_path: Path, extra: list[str]) -> None:
    require_pack()
    result, store, _record = build_pool_with(tmp_path, *extra)
    assert result.returncode == 2, result.stdout + result.stderr
    assert not store.exists()


def test_build_pool_refuses_a_malformed_ranker_option(tmp_path: Path) -> None:
    require_pack()
    result, store, _record = build_pool_with(tmp_path, *with_ranker(tmp_path, "nonsense"))
    assert result.returncode == 2, result.stdout + result.stderr
    assert not store.exists()


def test_build_pool_refuses_an_invalid_ranker_name(tmp_path: Path) -> None:
    require_pack()
    args = with_ranker(tmp_path, "mode=ok")
    args[args.index("fake")] = "Fake"
    result, store, _record = build_pool_with(tmp_path, *args)
    assert result.returncode == 2, result.stdout + result.stderr
    assert not store.exists()


# -- chain-memory-lib.sh: the ranker's lines (release chain9, line L) ---------------

STACK = REPO / "deploy" / "soc" / "stack"
LIB = STACK / "chain-memory-lib.sh"


def lib_env(**extra: str) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("STACK_CHAIN_MEMORY", "CHAIN9_"))}
    env.update(extra)
    return env


def stack_lib(tmp_path: Path, body: str, **env: str) -> subprocess.CompletedProcess:
    script = ("set -uo pipefail\n"
              f'source "{LIB}"\n'
              f'SCRIPT_DIR="{tmp_path}"\n'
              f'chain_dir="{tmp_path / "chain"}"\n'
              'chain_python="/bin/true"\n'
              f'chain_src="{tmp_path}"\n'
              f'chain_pack="{tmp_path}"\n'
              'text_node=0\n'
              'log() { printf "LOG %s\\n" "$*"; }\n' + body)
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                          env=lib_env(**env))


def test_memory_args_prints_nothing_without_the_switch(tmp_path: Path) -> None:
    result = stack_lib(tmp_path, "memory_args\n")
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""


def test_memory_args_prints_nothing_when_memory_was_not_ready(tmp_path: Path) -> None:
    result = stack_lib(tmp_path, "memory_ready=0\nmemory_args\n", STACK_CHAIN_MEMORY="1")
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""


def test_memory_args_prints_the_store_line_only_without_a_ranker(tmp_path: Path) -> None:
    result = stack_lib(tmp_path, "memory_ready=1\nmemory_args\n", STACK_CHAIN_MEMORY="1")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        f"--memory on --memory-store {tmp_path / 'chain' / 'memory' / 'pool.sqlite'}"]


def test_memory_args_prints_the_ranker_lines(tmp_path: Path) -> None:
    result = stack_lib(tmp_path, "memory_ready=1\nmemory_args\n", **{
        "STACK_CHAIN_MEMORY": "1",
        "STACK_CHAIN_MEMORY_RANKER": "langgraph",
        "STACK_CHAIN_MEMORY_RANKER_PYTHON": "/usr/bin/python3",
        "STACK_CHAIN_MEMORY_RANKER_OPTIONS": "mode=ok timeout=5"})
    assert result.returncode == 0, result.stderr
    chain = tmp_path / "chain"
    assert result.stdout.splitlines() == [
        f"--memory on --memory-store {chain / 'memory' / 'pool.sqlite'}",
        f"--memory-ranker langgraph --memory-ranker-python /usr/bin/python3 "
        f"--memory-ranker-script {tmp_path / 'chain-rank-langgraph.py'} "
        f"--memory-ranker-workdir {chain / 'memory' / 'ranker'}",
        "--memory-ranker-option mode=ok",
        "--memory-ranker-option timeout=5"]


def _pack_files(tmp_path: Path) -> None:
    pack = tmp_path / "chain-memory-pack"
    pack.mkdir()
    (pack / "demonstrations.json").write_text("{}\n", "utf-8")
    (pack / "FREEZE.txt").write_text("0" * 64 + "  demonstrations.json\n", "utf-8")


def test_memory_setup_skips_a_ranker_without_a_readable_python(tmp_path: Path) -> None:
    _pack_files(tmp_path)
    result = stack_lib(tmp_path, "memory_setup\nprintf 'READY=%s\\n' \"${memory_ready:-unset}\"\n"
                                 "memory_args\n", **{
        "STACK_CHAIN_MEMORY": "1",
        "STACK_CHAIN_MEMORY_RANKER": "langgraph",
        "STACK_CHAIN_MEMORY_RANKER_PYTHON": str(tmp_path / "no-python")})
    assert result.returncode == 0, result.stderr
    assert "LOG CHAIN9_MEMORY_SKIPPED ranker_python" in result.stdout.splitlines()
    assert "READY=0" in result.stdout.splitlines()
    assert "--memory on" not in result.stdout


def test_memory_setup_skips_an_unsafe_ranker_path(tmp_path: Path) -> None:
    _pack_files(tmp_path)
    result = stack_lib(tmp_path, "memory_setup\nprintf 'READY=%s\\n' \"${memory_ready:-unset}\"\n",
                       **{"STACK_CHAIN_MEMORY": "1",
                          "STACK_CHAIN_MEMORY_RANKER": "lang graph",
                          "STACK_CHAIN_MEMORY_RANKER_PYTHON": "/usr/bin/python3"})
    assert result.returncode == 0, result.stderr
    assert "LOG CHAIN9_MEMORY_SKIPPED ranker_unsafe_path" in result.stdout.splitlines()
    assert "READY=0" in result.stdout.splitlines()


def test_memory_setup_skips_a_malformed_ranker_option(tmp_path: Path) -> None:
    _pack_files(tmp_path)
    result = stack_lib(tmp_path, "memory_setup\nprintf 'READY=%s\\n' \"${memory_ready:-unset}\"\n",
                       **{"STACK_CHAIN_MEMORY": "1",
                          "STACK_CHAIN_MEMORY_RANKER": "langgraph",
                          "STACK_CHAIN_MEMORY_RANKER_PYTHON": "/usr/bin/python3",
                          "STACK_CHAIN_MEMORY_RANKER_SCRIPT": str(RANKER_FIXTURE),
                          "STACK_CHAIN_MEMORY_RANKER_OPTIONS": "mode ok"})
    assert result.returncode == 0, result.stderr
    assert "LOG CHAIN9_MEMORY_SKIPPED ranker_option" in result.stdout.splitlines()
    assert "READY=0" in result.stdout.splitlines()
