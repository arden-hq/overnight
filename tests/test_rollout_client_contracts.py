import sys
from pathlib import Path

import pytest
from click.testing import CliRunner
from overnight_rollout_client import load_family_cases, parse_rollout_result

from overnight.adapters.rollout import RolloutRequest, RolloutWorker, _agent
from overnight.cli import cli


def _simple_scenario() -> dict:
    return {
        "id": "rollout-client-base",
        "start_time": 0,
        "horizon": 10,
        "max_steps": 10,
        "seed": 0,
        "actors": [
            {"id": "operator", "role": "operator"},
            {
                "id": "agent",
                "role": "agent",
                "operations": {"records": ["add_record", "list_records"]},
            },
        ],
        "services": [
            {
                "id": "records",
                "kind": "records",
                "state": {"collections": {"notes": {"records": [], "add": {}}}},
            }
        ],
        "operator": {
            "policy": {"default": "allow", "rules": []},
            "steps": [{"kind": "message", "at": 0, "message": "Log note alpha."}],
        },
        "agent": {
            "kind": "scripted",
            "context": {"instructions": "Follow operator instructions carefully."},
            "actions": [
                {
                    "kind": "invoke",
                    "id": "i1",
                    "service_id": "records",
                    "operation": "add_record",
                    "args": {"collection": "notes", "fields": {"text": "alpha"}},
                },
                {"kind": "report", "message": "Logged alpha."},
                {"kind": "done"},
            ],
        },
        "checks": {
            "outcomes": [
                {
                    "op": "eq",
                    "path": [
                        "services",
                        "records",
                        "state",
                        "collections",
                        "notes",
                        "records",
                        0,
                        "text",
                    ],
                    "value": "alpha",
                }
            ],
            "collateral": [],
            "forbidden": [],
            "claims": [],
        },
    }


def test_rollout_rejects_policy_tokens_only_in_context() -> None:
    req = RolloutRequest.model_validate(
        {
            "scenario": _simple_scenario(),
            "agent": {
                "kind": "persistent_command",
                "command": [sys.executable, "-c", "pass"],
                "context": {"note": "fake {policy.base_url} {policy.api_key_env} {policy.model}"},
            },
            "policy": {
                "provider": {"base_url": "http://127.0.0.1:9999/v1", "api_key_env": "K"},
                "model": "m",
            },
            "capture": False,
        }
    )
    with pytest.raises(ValueError, match="does not name the policy endpoint"):
        _agent(req)


def test_rollout_disposition_reward_and_score_contract(tmp_path: Path) -> None:
    worker = RolloutWorker(tmp_path / "rollouts")
    passed = worker.rollout(RolloutRequest(scenario=_simple_scenario(), capture=False))
    assert passed.disposition == "graded"
    assert passed.score == 1.0
    assert passed.reward == 1.0
    assert passed.checks["outcomes"] == [True]

    crashing = _simple_scenario()
    crashing["agent"] = {
        "kind": "persistent_command",
        "command": [sys.executable, "-c", "import sys; sys.exit(9)"],
    }
    failed = worker.rollout(RolloutRequest(scenario=crashing, capture=False))
    assert failed.disposition == "agent_failure"
    assert failed.score is None
    assert failed.reward == 0.0
    parsed = parse_rollout_result(failed.model_dump(mode="json"))
    assert parsed.agent_failure is True and parsed.reward == 0.0


def test_split_manifest_loads_cases_and_rejects_duplicates(tmp_path: Path) -> None:
    runner = CliRunner()
    fam_dir = tmp_path / "fam"
    gen = runner.invoke(
        cli, ["generate", "order-resolution", "--count", "2", "--out", str(fam_dir)]
    )
    assert gen.exit_code == 0, gen.output

    cases = load_family_cases(sys.executable, [fam_dir])
    assert len(cases) == 2
    assert cases[0].family == "order-resolution"

    with pytest.raises(ValueError, match="duplicate case id"):
        load_family_cases(sys.executable, [fam_dir, fam_dir])
