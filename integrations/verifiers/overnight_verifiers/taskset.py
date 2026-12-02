from pathlib import Path
from typing import Any

import verifiers.v1 as vf
from overnight_rollout_client import (
    check_split,
    has_persona,
    load_family_cases,
    overnight_python,
    parse_rollout_result,
)
from pydantic import Field

__all__ = [
    "ENGINE_SIDE_4XX",
    "UNANSWERED_WHEN_CANCELLED",
    "OvernightData",
    "OvernightError",
    "OvernightTask",
    "OvernightTaskset",
    "OvernightTasksetConfig",
    "check_split",
    "engine_fault",
    "failed_on_engine_side",
    "has_persona",
    "overnight_python",
    "result_unless_agent_ran_out_of_time",
]


class OvernightError(Exception):
    """Overnight could not run or grade the episode, or the model engine failed under it. The
    rollout errors and a trainer drops it."""


ENGINE_SIDE_4XX = frozenset({408, 429})


def failed_on_engine_side(status: int | None) -> bool:
    transport_fault = status is None
    return transport_fault or status >= 500 or status in ENGINE_SIDE_4XX


def engine_fault(trace: vf.Trace) -> str | None:
    for call in trace.calls:
        error = call.error
        if error is not None and failed_on_engine_side(error.status_code):
            return f"{error.type} (status {error.status_code}): {error.message}"
    return None


UNANSWERED_WHEN_CANCELLED = "overnight_unanswered_calls"
SETUP_TIMEOUT_FLAG = "overnight_setup_timeout"


def result_unless_agent_ran_out_of_time(trace: vf.Trace) -> dict[str, Any] | None:
    result = trace.info.get("overnight")
    if result is not None:
        return result
    fault = engine_fault(trace)
    if fault is not None:
        raise OvernightError(f"the model engine failed under the policy: {fault}")
    if trace.info.get(UNANSWERED_WHEN_CANCELLED):
        raise OvernightError(
            f"the rollout stopped (stop {trace.stop_condition}) with "
            f"{trace.info[UNANSWERED_WHEN_CANCELLED]} policy call(s) the harness got no answer to"
        )
    if trace.info.get(SETUP_TIMEOUT_FLAG):
        raise OvernightError("the rollout timed out before the worker finished starting")
    if trace.stop_condition == "agent_timeout":
        return None
    raise OvernightError(
        f"Overnight returned no result for this rollout (stop {trace.stop_condition})"
    )


class OvernightTasksetConfig(vf.TasksetConfig):
    family: Path | None = None
    """A directory written by `overnight generate ... --out DIR` (it holds `family.json`)."""
    families: list[Path] = Field(default_factory=list)
    """Optional list of generated family directories for multi-family training."""
    held_out: list[Path] = Field(default_factory=list)
    """Hand-written scenario and suite folders the family must not overlap. Default: the
    repository's `examples`, as `overnight.families.split` defaults."""
    python: str = Field(default_factory=overnight_python)
    """Overnight's interpreter. Default: `OVERNIGHT_PYTHON`."""


class OvernightData(vf.TaskData):
    # verifiers needs an opening prompt; Overnight's runner sends the agent's actual messages.
    prompt: str = "An Overnight episode."
    scenario: dict[str, Any]
    """The case's scenario document, with its checks; it never reaches the agent from here."""
    family: str
    seed: int


class OvernightTask(vf.Task[OvernightData]):
    """One Overnight episode. Its reward is Overnight's score; an episode the agent under
    training broke, or ran out of time on, scores 0, and one Overnight could not grade never
    reaches scoring."""

    @vf.reward
    async def overnight_score(self, trace: vf.Trace) -> float:
        result = result_unless_agent_ran_out_of_time(trace)
        if result is None:
            return 0.0
        return parse_rollout_result(result, OvernightError).reward

    @vf.metric
    async def overnight_passed(self, trace: vf.Trace) -> float:
        result = result_unless_agent_ran_out_of_time(trace)
        if result is None:
            return 0.0
        return float(parse_rollout_result(result, OvernightError).passed)


class OvernightTaskset(vf.Taskset[OvernightTask, OvernightTasksetConfig]):
    def load(self):
        folders = list(self.config.families)
        if self.config.family is not None:
            folders.insert(0, self.config.family)
        if not folders:
            raise ValueError("set --env.taskset.family to a generated family directory")
        cases = load_family_cases(self.config.python, folders, self.config.held_out)
        for case in cases:
            data = OvernightData(
                id=case.id,
                name=case.id,
                scenario=case.scenario,
                family=case.family,
                seed=case.seed,
            )
            yield OvernightTask(data, self.config.task)
