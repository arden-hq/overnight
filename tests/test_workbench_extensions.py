import json
from pathlib import Path

import httpx
import pytest

from overnight.adapters.workbench import (
    WorkbenchConfig,
    create_app,
    encode_id,
    response_schema,
)
from overnight.adapters.workbench.models import open_regular_rel
from overnight.execution.suite_report import (
    ArmReport,
    ArmSpend,
    CaseResult,
    OutcomeCounts,
    SuiteReport,
)


def _client(app) -> httpx.Client:
    transport = httpx.ASGITransport(app=app)

    class _SyncClient:
        def __init__(self) -> None:
            import asyncio

            self._loop = asyncio.new_event_loop()
            self._async = httpx.AsyncClient(
                transport=transport,
                base_url="http://127.0.0.1:4174",
            )

        def request(self, method: str, url: str, **kwargs) -> httpx.Response:
            return self._loop.run_until_complete(self._async.request(method, url, **kwargs))

        def get(self, url: str, **kwargs) -> httpx.Response:
            return self.request("GET", url, **kwargs)

        def post(self, url: str, **kwargs) -> httpx.Response:
            return self.request("POST", url, **kwargs)

    return _SyncClient()  # type: ignore[return-value]


def test_encode_id_plain_root_is_collision_free() -> None:
    keys = [
        encode_id(0, ("1", "a"), plain_root=True),
        encode_id(1, ("a",), plain_root=True),
        encode_id(0, ("r1", "a"), plain_root=True),
        encode_id(0, ("a",), plain_root=True),
        encode_id(1, ("r1", "a"), plain_root=True),
    ]
    assert len(set(keys)) == len(keys)
    assert encode_id(0, ("catering-chaos",), plain_root=True) == "catering-chaos"
    assert encode_id(0, ("group", "catering")) == "0~group~catering"


def test_workbench_suites_families_qa_evidence_and_indexed_entries(tmp_path: Path) -> None:
    runs_root = tmp_path / "runs"
    scenarios_root = tmp_path / "scenarios"
    runs_root.mkdir()
    scenarios_root.mkdir()

    scenario_doc = {
        "id": "qa-demo",
        "start_time": 0,
        "horizon": 10,
        "max_steps": 10,
        "seed": 1,
        "actors": [
            {"id": "operator", "role": "operator"},
            {
                "id": "agent",
                "role": "agent",
                "operations": {"records": ["add_record"]},
            },
        ],
        "services": [
            {
                "id": "records",
                "kind": "records",
                "state": {"collections": {"notes": {"records": [], "add": {}}}},
            }
        ],
        "operator": {"policy": {"default": "allow", "rules": []}, "steps": []},
        "agent": {
            "kind": "scripted",
            "actions": [
                {
                    "kind": "invoke",
                    "id": "call-1",
                    "service_id": "records",
                    "operation": "add_record",
                    "args": {
                        "collection": "notes",
                        "fields": {"text": "done"},
                    },
                },
                {"kind": "done"},
            ],
        },
        "checks": {
            "outcomes": [
                {
                    "label": "note added",
                    "op": "count",
                    "path": ["services", "records", "state", "collections", "notes", "records"],
                    "where": {"text": "done"},
                    "count": 1,
                }
            ],
            "collateral": [],
            "forbidden": [],
            "claims": [],
        },
    }
    (scenarios_root / "qa-demo.json").write_text(json.dumps(scenario_doc))

    run_dir = runs_root / "sample-run"
    run_dir.mkdir()
    (run_dir / "resolved-scenario.json").write_text(json.dumps(scenario_doc))
    (run_dir / "verdict.json").write_text(
        json.dumps(
            {
                "verdict": "invalid",
                "run_status": "invalid",
                "outcomes": [],
                "collateral": [],
                "claims": [],
                "forbidden_trace_sequences": [],
            }
        )
    )
    (run_dir / "trace.jsonl").write_text(
        json.dumps({"sequence": 1, "time": 0, "kind": "agent_wait", "payload": {}})
        + "\n"
        + json.dumps({"sequence": 2, "time": 1, "kind": "agent_done", "payload": {}})
        + "\n"
    )
    (run_dir / "stderr.log").write_text("line 1\nline 2\n")
    (run_dir / "capture").mkdir()
    (run_dir / "capture" / "calls.jsonl").write_text('{"call": 1}\n')
    secret = tmp_path / "secret.txt"
    secret.write_text("do not serve")
    (run_dir / "native.jsonl").symlink_to(secret)

    suite_dir = runs_root / "demo-suite"
    suite_dir.mkdir()
    (suite_dir / "suite.json").write_text(json.dumps({"id": "demo-suite"}))
    report = SuiteReport(
        suite_id="demo-suite",
        attempts=1,
        cases=1,
        resamples=100,
        bootstrap_seed=0,
        leader="arm-a",
        baseline_arm="arm-a",
        complete=True,
        arms=[
            ArmReport(
                arm_id="arm-a",
                ranked=True,
                mean=1.0,
                score=1.0,
                interval=None,
                score_interval=None,
                crash_inclusive_mean=1.0,
                pass_all=1.0,
                pass_any=1.0,
                rerun_flip=None,
                counts=OutcomeCounts(
                    passed=1,
                    failed=0,
                    agent_failed=0,
                    unknown=0,
                    invalid=0,
                    error=0,
                    missing=0,
                    retries=0,
                ),
                versus_leader=None,
                versus_baseline=None,
                paired_deltas=[],
                spend=ArmSpend(),
                cases=[
                    CaseResult(
                        case_id="case-1",
                        passes=1,
                        scored=1,
                        outcomes=["passed"],
                        scores=[1.0],
                    )
                ],
            )
        ],
    )
    (suite_dir / "report.json").write_text(report.model_dump_json())

    app = create_app(WorkbenchConfig(runs_roots=[runs_root], scenarios_roots=[scenarios_root]))
    client = _client(app)

    families_resp = client.get("/api/families")
    assert families_resp.status_code == 200
    family_ids = {item["id"] for item in families_resp.json()["families"]}
    assert family_ids == {"order-resolution"}

    # Suites list & detail.
    suites_resp = client.get("/api/suites")
    assert suites_resp.status_code == 200
    suites = suites_resp.json()["suites"]
    assert len(suites) == 1
    assert suites[0]["suite_id"] == "demo-suite"
    suite_detail = client.get(f"/api/suites/{suites[0]['id']}")
    assert suite_detail.status_code == 200
    assert suite_detail.json()["report"]["leader"] == "arm-a"

    # Scenario QA runs model-free and passes on valid scripted scenario.
    qa_resp = client.post("/api/scenarios/qa-demo/qa", json={})
    assert qa_resp.status_code == 200, qa_resp.text
    assert qa_resp.json()["status"] == "ok", qa_resp.json()

    # Indexed entry lookup works and invalid run verdict is preserved.
    run_id = "0~sample-run"
    run_detail = client.get(f"/api/runs/{run_id}")
    assert run_detail.status_code == 200
    assert run_detail.json()["verdict"] == "invalid"
    entry_2 = client.get(f"/api/runs/{run_id}/entries/2")
    assert entry_2.status_code == 200
    assert entry_2.json()["entry"]["kind"] == "agent_done"
    assert client.get(f"/api/runs/{run_id}/entries/99").status_code == 404

    # Native evidence lists regular allowlisted files only (skips symlinked native.jsonl).
    ev_list = client.get(f"/api/runs/{run_id}/evidence")
    assert ev_list.status_code == 200
    ev_names = {item["name"] for item in ev_list.json()["files"]}
    assert ev_names == {"stderr.log", "capture/calls.jsonl"}
    ev_body = client.get(f"/api/runs/{run_id}/evidence/stderr.log")
    assert ev_body.status_code == 200
    assert ev_body.json()["content"] == "line 1\nline 2\n"
    assert client.get(f"/api/runs/{run_id}/evidence/native.jsonl").status_code == 404
    assert client.get(f"/api/runs/{run_id}/evidence/verdict.json").status_code == 404


def test_response_schema_exports_typed_verdict_and_new_models() -> None:
    schema = response_schema()
    assert isinstance(schema, dict)
    defs = schema["$defs"]
    assert isinstance(defs, dict)
    assert "Verdict" in defs
    assert set(defs["Verdict"]["enum"]) == {"passed", "failed", "unknown", "invalid"}
    for model_name in ("SuiteList", "SuiteDetail", "ScenarioQa", "FamilyList", "EvidenceList"):
        assert model_name in schema["properties"]


@pytest.mark.parametrize("bad", ["../etc/passwd", "a~..~b"])
def test_bad_suite_ids_rejected(tmp_path: Path, bad: str) -> None:
    app = create_app(WorkbenchConfig(runs_roots=[tmp_path], scenarios_roots=[]))
    client = _client(app)
    assert client.get(f"/api/suites/{bad}").status_code in (400, 404)


def test_encode_id_escapes_tilde_in_segment() -> None:
    assert encode_id(0, ("a~b",)) != encode_id(0, ("a", "b"))
    assert encode_id(0, ("a~b",)) == "0~a%7Eb"


def test_native_evidence_discovers_agent_generation_layout_and_skips_symlinks(
    tmp_path: Path,
) -> None:
    runs_root = tmp_path / "runs"
    run_dir = runs_root / "gen-run"
    gen_dir = run_dir / "agent" / "connector-0-generation-0"
    gen_dir.mkdir(parents=True)
    (run_dir / "resolved-scenario.json").write_text(
        json.dumps({"id": "demo", "agent": {"kind": "harness"}, "services": [], "checks": {}})
    )
    (gen_dir / "native.jsonl").write_text('{"event": "ok"}\n')
    (run_dir / "agent" / "connector-0-generation-0.egress.log").write_text("allowed\n")
    secret = tmp_path / "secret.txt"
    secret.write_text("nope")
    (gen_dir / "linked.log").symlink_to(secret)

    app = create_app(WorkbenchConfig(runs_roots=[runs_root], scenarios_roots=[]))
    client = _client(app)
    listing = client.get("/api/runs/0~gen-run/evidence")
    assert listing.status_code == 200
    names = {item["name"] for item in listing.json()["files"]}
    assert "agent/connector-0-generation-0/native.jsonl" in names
    assert "agent/connector-0-generation-0.egress.log" in names
    assert "agent/connector-0-generation-0/linked.log" not in names

    content = client.get("/api/runs/0~gen-run/evidence/agent/connector-0-generation-0/native.jsonl")
    assert content.status_code == 200
    assert content.json()["content"] == '{"event": "ok"}\n'
    assert (
        client.get(
            "/api/runs/0~gen-run/evidence/agent/connector-0-generation-0/linked.log"
        ).status_code
        == 404
    )


def test_open_regular_rel_rejects_directory_without_double_close(tmp_path: Path) -> None:
    (tmp_path / "subdir").mkdir()
    with pytest.raises(OSError, match="not a regular file"):
        open_regular_rel(tmp_path, "subdir")
