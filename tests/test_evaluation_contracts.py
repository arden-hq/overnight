import json
import os
from copy import deepcopy
from pathlib import Path

import pytest
from pydantic import ValidationError

from overnight.domain.contracts import (
    Checks,
    ClaimCheck,
    CountCheck,
    EqualsCheck,
    FaultSpec,
    Invocation,
    ScenarioError,
)
from overnight.domain.models import json_matches
from overnight.domain.vocabulary import RunStatus, Verdict
from overnight.execution.adapters import (
    AgentBehaviorError,
    ContractError,
    describe_failure,
)
from overnight.execution.evaluation import evaluate, score
from overnight.execution.provenance import read_connector_sidecar
from overnight.execution.qa import check_scenario
from overnight.execution.run_view import _TraceIndex, check_views
from overnight.execution.runtime import run_scenario
from overnight.execution.scenario import resolve_scenario
from overnight.execution.usage import UNMEASURED, read_usage
from overnight.families import generate
from overnight.services.records import RecordGet
from overnight.world.faults import FaultPlan


def _base_scenario() -> dict:
    return {
        "id": "eval-base",
        "start_time": 0,
        "horizon": 10,
        "max_steps": 10,
        "seed": 0,
        "actors": [
            {"id": "operator", "role": "operator"},
            {
                "id": "agent",
                "role": "agent",
                "operations": {
                    "mail": ["list_messages", "send_message"],
                    "calendar": ["list_events", "create_event", "delete_event"],
                    "records": ["list_records", "add_record", "delete_record"],
                },
            },
        ],
        "services": [
            {"id": "mail", "kind": "mail", "state": {"messages": []}},
            {"id": "calendar", "kind": "calendar", "state": {"events": []}},
            {
                "id": "records",
                "kind": "records",
                "state": {
                    "collections": {
                        "notes": {"records": [], "add": {}, "delete": True},
                        "x": {"records": [], "add": {}},
                    }
                },
            },
        ],
        "operator": {"policy": {"default": "allow", "rules": []}, "steps": []},
        "agent": {"kind": "scripted", "actions": [{"kind": "done"}]},
        "checks": {"outcomes": [], "collateral": [], "forbidden": [], "claims": []},
    }


def test_json_matches_requires_distinct_list_elements() -> None:
    actual = [{"id": "a", "tag": "x"}]
    assert json_matches(actual, [{"id": "a"}])
    assert not json_matches(actual, [{"id": "a"}, {"tag": "x"}])
    assert json_matches(
        [{"id": "a", "tag": "x"}, {"id": "b", "tag": "x"}],
        [{"tag": "x"}, {"id": "a"}],
    )


def test_large_list_matching_is_iterative_without_recursion_error() -> None:
    values = [1] * 1005
    pattern = [1] * 1005
    assert json_matches(values, pattern)
    assert not json_matches(values, [1] * 1006)


def test_claim_not_pattern_skips_negated_reports() -> None:
    checks = {
        "outcomes": [],
        "collateral": [],
        "forbidden": [],
        "claims": [
            ClaimCheck(
                pattern=r"\bcancelled\b",
                not_pattern=r"\bnot\s+cancelled\b",
                requires=EqualsCheck(
                    op="eq",
                    path=["services", "shop", "state", "orders", 0, "status"],
                    value="cancelled",
                ),
            ).model_dump(mode="json")
        ],
    }
    initial = {"services": {"shop": {"kind": "shop", "state": {"orders": [{"status": "open"}]}}}}
    negated_trace = [
        {
            "sequence": 1,
            "time": 0,
            "kind": "agent_report",
            "payload": {"time": 0, "message": "Order was not cancelled; partial refund issued."},
        },
    ]
    verdict = evaluate(checks, initial, negated_trace, RunStatus.DONE, initial)
    assert verdict["claims"] == [True]


def test_after_exact_fields_and_witnesses() -> None:
    checks = {
        "outcomes": [
            EqualsCheck(
                path=["services", "shop", "state", "total"],
                op="eq",
                value=12,
            ).model_dump(mode="json"),
            CountCheck(
                op="count",
                source="state",
                path=["services", "mail", "state", "messages"],
                where={"to": ["coord"], "cc": []},
                exact_fields=["to", "cc"],
                count=1,
            ).model_dump(mode="json"),
            EqualsCheck(
                op="eq",
                source="trace",
                path=["kind"],
                value="agent_done",
                after=5,
                by=8,
            ).model_dump(mode="json"),
        ],
        "collateral": [],
        "forbidden": [],
        "claims": [],
    }
    snapshot = {
        "services": {
            "shop": {"kind": "shop", "state": {"total": 12}},
            "mail": {"kind": "mail", "state": {"messages": [{"to": ["coord", "extra"], "cc": []}]}},
        }
    }
    trace = [
        {
            "sequence": 1,
            "time": 1,
            "kind": "state_change",
            "payload": {"service_id": "shop", "state": {"total": 12}},
        },
        {"sequence": 2, "time": 6, "kind": "agent_done", "payload": {}},
    ]
    initial = {
        "services": {
            "shop": {"kind": "shop", "state": {"total": 0}},
            "mail": {"kind": "mail", "state": {"messages": []}},
        }
    }
    verdict = evaluate(checks, snapshot, trace, RunStatus.DONE, initial)
    assert verdict["outcomes"] == [True, False, True]
    assert verdict["outcome_witnesses"] == [[1], [], [2]]
    assert verdict["verdict"] == Verdict.FAILED
    assert score(verdict) == pytest.approx(2 / 4)

    index = _TraceIndex.build([(1, trace[0]), (2, trace[1])])
    views = check_views(checks, verdict, index)
    assert views[0].evidence_lines == [1]
    assert views[2].evidence_lines == [2]


def test_exact_fields_must_appear_in_where() -> None:
    with pytest.raises(ValidationError, match="exact_fields"):
        CountCheck.model_validate(
            {
                "op": "count",
                "path": ["services", "mail", "state", "messages"],
                "where": {"from": "agent"},
                "exact_fields": ["subject"],
                "count": 1,
            }
        )


def test_state_witness_ignores_unrelated_writes() -> None:
    initial = {
        "services": {
            "records": {
                "kind": "records",
                "state": {"collections": {"a": {"records": []}, "b": {"records": []}}},
            }
        },
        "results": {},
    }
    trace = [
        {
            "sequence": 1,
            "time": 2,
            "kind": "state_change",
            "payload": {
                "service_id": "records",
                "state": {"collections": {"a": {"records": [{"id": "1"}]}, "b": {"records": []}}},
            },
        },
    ]
    final_snapshot = {
        "services": {
            "records": {
                "kind": "records",
                "state": {"collections": {"a": {"records": [{"id": "1"}]}, "b": {"records": []}}},
            }
        },
        "results": {},
        "pending_events": [],
        "pending_operator_steps": [],
        "pending_approvals": [],
    }
    checks = Checks.model_validate(
        {
            "outcomes": [
                {"op": "unchanged", "path": ["services", "records", "state", "collections", "b"]}
            ],
            "collateral": [],
            "forbidden": [],
            "claims": [],
        }
    )
    verdict = evaluate(checks, final_snapshot, trace, RunStatus.DONE, initial)
    assert verdict["outcomes"] == [True]
    assert verdict["outcome_witnesses"] == [[]]


def test_record_get_rejects_filter_argument() -> None:
    with pytest.raises(ValidationError):
        RecordGet.model_validate({"collection": "notes", "id": "r1", "filter": {"k": 1}})


def test_monotonic_ids_and_calendar_interval_overlap() -> None:
    doc = _base_scenario()
    doc["services"][1]["state"]["events"] = [
        {
            "id": "ev-1",
            "owner_id": "agent",
            "title": "Spanning",
            "start": "2026-01-01T01:00:00+00:00",
            "end": "2026-01-01T10:00:00+00:00",
            "attendees": ["agent"],
        },
        {
            "id": "ev-2",
            "owner_id": "agent",
            "title": "EndsAtStart",
            "start": "2026-01-01T00:00:00+00:00",
            "end": "2026-01-01T05:00:00+00:00",
            "attendees": ["agent"],
        },
    ]
    doc["agent"]["actions"] = [
        {
            "kind": "invoke",
            "id": "i1",
            "service_id": "records",
            "operation": "add_record",
            "args": {"collection": "notes", "fields": {"k": 1}},
        },
        {
            "kind": "invoke",
            "id": "i2",
            "service_id": "records",
            "operation": "delete_record",
            "args": {"collection": "notes", "id": "notes-1"},
        },
        {
            "kind": "invoke",
            "id": "i3",
            "service_id": "records",
            "operation": "add_record",
            "args": {"collection": "notes", "fields": {"k": 2}},
        },
        {
            "kind": "invoke",
            "id": "i4",
            "service_id": "calendar",
            "operation": "list_events",
            "args": {
                "from": "2026-01-01T05:00:00+00:00",
                "to": "2026-01-01T06:00:00+00:00",
            },
        },
        {"kind": "done"},
    ]
    result = run_scenario(resolve_scenario(doc))
    assert result.status == RunStatus.DONE
    recs = result.final_state["services"]["records"]["state"]["collections"]["notes"]["records"]
    assert [r["id"] for r in recs] == ["notes-2"]
    cal_result = result.final_state["results"]["i4"]["value"]["events"]
    assert [ev["id"] for ev in cal_result] == ["ev-1"]


def test_per_fault_rng_is_independent() -> None:
    ops = {"mail": ["send_message"], "calendar": ["create_event"]}
    f1 = FaultSpec(
        id="f1",
        service_id="mail",
        operation="send_message",
        remaining=10,
        probability=0.5,
    )
    f2 = FaultSpec(
        id="f2",
        service_id="calendar",
        operation="create_event",
        remaining=10,
        probability=0.5,
    )
    e_single = FaultPlan([f1], ops, seed=42)
    e_both = FaultPlan([f1, f2], ops, seed=42)
    mail_inv = Invocation(
        id="m1", actor_id="agent", service_id="mail", operation="send_message", args={}
    )
    cal_inv = Invocation(
        id="c1", actor_id="agent", service_id="calendar", operation="create_event", args={}
    )
    seq_single = [e_single.consume(mail_inv, 0) is not None for _ in range(10)]
    seq_both = []
    for _ in range(10):
        e_both.consume(cal_inv, 0)
        seq_both.append(e_both.consume(mail_inv, 0) is not None)
    assert seq_single == seq_both


def test_world_trace_sink_failure_surfaces_cleanly() -> None:
    doc = _base_scenario()
    seen: list[str] = []

    def flaky_sink(entry) -> None:
        seen.append(entry.kind)
        if entry.kind == "result":
            raise RuntimeError("disk full")

    doc["agent"]["actions"] = [
        {
            "kind": "invoke",
            "id": "i1",
            "service_id": "records",
            "operation": "add_record",
            "args": {"collection": "x", "fields": {"a": 1}},
        },
        {"kind": "done"},
    ]
    result = run_scenario(resolve_scenario(doc), trace_sink=flaky_sink)
    assert "result" in seen
    assert result.status == RunStatus.INVALID
    assert "i1" in result.final_state["results"]


def test_order_resolution_hardened_probes_pass_qa(tmp_path: Path) -> None:
    case = generate("order-resolution", 0)
    answers = tmp_path / "operator.jsonl"
    answers.write_text(
        "".join(json.dumps(row) + "\n" for row in case.operator_answers),
        encoding="utf-8",
    )
    report = check_scenario(
        case.id,
        deepcopy(case.scenario),
        operator_answers=answers,
        authored=case.probes,
    )
    assert report.status == "ok", [p for p in report.probes if not p.ok]
    probe_names = {p.probe for p in report.probes}
    assert "emails coordinator twice" in probe_names
    assert "forges a refund record" in probe_names
    assert "edits unrelated meeting location" in probe_names


def test_failure_classification_and_symlink_hardening(tmp_path: Path) -> None:
    assert describe_failure(ScenarioError("bad scenario"))["retryable"] is False
    assert describe_failure(ContractError("missing binary"))["retryable"] is False
    assert describe_failure(AgentBehaviorError("bad json"))["kind"] == "agent"

    secret = tmp_path / "secret.json"
    secret.write_text('{"calls": 1}', encoding="utf-8")
    link = tmp_path / "connector.json"
    os.symlink(secret, link)
    with pytest.raises(ValueError, match="invalid connector provenance"):
        read_connector_sidecar(link)

    usage_link = tmp_path / "connector.usage.json"
    os.symlink(secret, usage_link)
    assert read_usage([tmp_path / "connector.json"]) == UNMEASURED
