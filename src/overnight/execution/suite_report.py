import random
import statistics
from collections.abc import Callable, Iterable, Mapping, Sequence
from math import comb
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from overnight.execution.suite import Suite

type AttemptOutcome = Literal[
    "passed", "failed", "agent_failed", "unknown", "invalid", "error", "missing"
]

SCORED: frozenset[str] = frozenset({"passed", "failed", "unknown"})
MIN_INTERVAL_CASES = 5
_ROUNDING = 12


class ReportModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class OutcomeCounts(ReportModel):
    passed: int
    failed: int
    agent_failed: int
    unknown: int
    invalid: int
    error: int
    missing: int
    retries: int


class ArmSpend(ReportModel):
    seconds: float | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_usd: float | None = None
    seconds_per_attempt: float | None = None
    cost_per_pass: float | None = None
    operator_calls: int | None = None
    operator_cost_usd: float | None = None


class CaseResult(ReportModel):
    case_id: str
    passes: int
    scored: int
    outcomes: list[AttemptOutcome]
    scores: list[float | None]


class LeaderComparison(ReportModel):
    leader: str
    difference: float
    interval: tuple[float, float] | None
    tied: bool | None
    swap_flip: float | None


class PairedDelta(ReportModel):
    case_id: str
    parent_case: str
    difference: float


class ArmReport(ReportModel):
    arm_id: str
    ranked: bool
    mean: float | None
    score: float | None
    interval: tuple[float, float] | None
    score_interval: tuple[float, float] | None = None
    crash_inclusive_mean: float | None = None
    pass_all: float | None
    pass_any: float | None
    rerun_flip: float | None
    counts: OutcomeCounts
    versus_leader: LeaderComparison | None
    versus_baseline: LeaderComparison | None = None
    paired_deltas: list[PairedDelta] = Field(default_factory=list)
    spend: ArmSpend
    cases: list[CaseResult]


class SuiteReport(ReportModel):
    suite_id: str
    attempts: int
    cases: int
    resamples: int
    bootstrap_seed: int
    leader: str | None
    baseline_arm: str | None = None
    complete: bool
    arms: list[ArmReport]


def _pass_values(outcomes: Sequence[AttemptOutcome]) -> list[int]:
    return [1 if outcome == "passed" else 0 for outcome in outcomes if outcome in SCORED]


def _case_scores(
    outcomes: Sequence[AttemptOutcome], scores: Sequence[float | None] | None
) -> list[float | None]:
    if scores is None:
        return [None] * len(outcomes)
    return [
        value if outcome in SCORED else None
        for outcome, value in zip(outcomes, scores, strict=True)
    ]


def _score_mean(cells: Sequence[Sequence[float | None]]) -> float | None:
    means: list[float] = []
    for cell in cells:
        values = [value for value in cell if value is not None]
        if not values or len(values) != len(cell):
            return None
        means.append(sum(values) / len(values))
    return sum(means) / len(means) if means else None


def rerun_flip(values: Sequence[int]) -> float | None:
    total, passes = len(values), sum(values)
    if total < 2:
        return None
    return 2 * passes * (total - passes) / (total * (total - 1))


def swap_flip(left: Sequence[int], right: Sequence[int]) -> float:
    left_rate, right_rate = sum(left) / len(left), sum(right) / len(right)
    return left_rate * (1 - right_rate) + right_rate * (1 - left_rate)


def pass_all(values: Sequence[int], attempts: int) -> float:
    return comb(sum(values), attempts) / comb(len(values), attempts)


def pass_any(values: Sequence[int], attempts: int) -> float:
    return 1 - comb(len(values) - sum(values), attempts) / comb(len(values), attempts)


def _interval(samples: Sequence[float]) -> tuple[float, float]:
    rounded = [round(sample, _ROUNDING) for sample in samples]
    quantiles = statistics.quantiles(rounded, n=40, method="inclusive")
    return quantiles[0], quantiles[-1]


def _with_rates(spend: ArmSpend, passes: int, ran: int) -> ArmSpend:
    return spend.model_copy(
        update={
            "seconds_per_attempt": None
            if spend.seconds is None or not ran
            else spend.seconds / ran,
            "cost_per_pass": spend.cost_usd / passes
            if spend.cost_usd is not None and passes
            else None,
        }
    )


def _cell_mean(
    cells: Sequence[Sequence[int]], metric: Callable[[Sequence[int], int], float], attempts: int
) -> float:
    return sum(metric(cell, attempts) for cell in cells) / len(cells)


def _flip_mean(cells: Sequence[Sequence[int]]) -> float | None:
    flips = [flip for flip in map(rerun_flip, cells) if flip is not None]
    return sum(flips) / len(flips) if flips else None


def _counts(outcomes: Iterable[AttemptOutcome], retries: int) -> OutcomeCounts:
    items = list(outcomes)
    return OutcomeCounts(
        passed=items.count("passed"),
        failed=items.count("failed"),
        agent_failed=items.count("agent_failed"),
        unknown=items.count("unknown"),
        invalid=items.count("invalid"),
        error=items.count("error"),
        missing=items.count("missing"),
        retries=retries,
    )


def _bootstrap_clusters(
    arms: Mapping[str, Sequence[Sequence[float]]],
    clusters: Sequence[Sequence[int]],
    resamples: int,
    seed: int,
) -> dict[str, list[float]]:
    """Two-stage cluster bootstrap: resample clusters (families or singleton cases), then attempts."""
    rng = random.Random(f"overnight-suite-v1:{seed}")
    num_clusters = len(clusters)
    samples: dict[str, list[float]] = {arm: [] for arm in arms}
    for _ in range(resamples):
        drawn_clusters = rng.choices(range(num_clusters), k=num_clusters)
        drawn_cases = [
            case_idx for cluster_idx in drawn_clusters for case_idx in clusters[cluster_idx]
        ]
        total_cases = len(drawn_cases)
        for arm, cells in arms.items():
            total = 0.0
            for case_idx in drawn_cases:
                attempts = cells[case_idx]
                total += sum(rng.choices(attempts, k=len(attempts))) / len(attempts)
            samples[arm].append(total / total_cases)
    return samples


def _case_clusters(suite: Suite) -> list[list[int]]:
    grouped: dict[str, list[int]] = {}
    order: list[str] = []
    for index, case in enumerate(suite.cases):
        key = f"family:{case.family}" if case.family is not None else f"case:{case.id}"
        if key not in grouped:
            grouped[key] = []
            order.append(key)
        grouped[key].append(index)
    return [grouped[key] for key in order]


def _crash_inclusive_mean(all_outcomes: Sequence[Sequence[AttemptOutcome]]) -> float | None:
    means: list[float] = []
    for items in all_outcomes:
        eligible = [
            1.0 if outcome == "passed" else 0.0
            for outcome in items
            if outcome in SCORED or outcome == "agent_failed"
        ]
        if not eligible:
            return None
        means.append(sum(eligible) / len(eligible))
    return sum(means) / len(means) if means else None


def _paired_deltas(suite: Suite, case_rates: Mapping[str, float]) -> list[PairedDelta]:
    deltas: list[PairedDelta] = []
    for case in suite.cases:
        if (
            case.parent_case is not None
            and case.id in case_rates
            and case.parent_case in case_rates
        ):
            deltas.append(
                PairedDelta(
                    case_id=case.id,
                    parent_case=case.parent_case,
                    difference=case_rates[case.id] - case_rates[case.parent_case],
                )
            )
    return deltas


def _compare_arms(
    arm_id: str,
    reference_id: str,
    means: Mapping[str, float],
    values: Mapping[str, Sequence[Sequence[int]]],
    samples: Mapping[str, Sequence[float]],
    enough_clusters: bool,
) -> LeaderComparison:
    interval = (
        _interval(
            [
                left - right
                for left, right in zip(samples[arm_id], samples[reference_id], strict=True)
            ]
        )
        if enough_clusters and arm_id in samples and reference_id in samples
        else None
    )
    cells = values[arm_id]
    return LeaderComparison(
        leader=reference_id,
        difference=means[arm_id] - means[reference_id],
        interval=interval,
        tied=None if interval is None else interval[0] <= 0 <= interval[1],
        swap_flip=sum(
            swap_flip(mine, theirs)
            for mine, theirs in zip(cells, values[reference_id], strict=True)
        )
        / len(cells),
    )


def summarize_suite(
    suite: Suite,
    outcomes: Mapping[tuple[str, str], Sequence[AttemptOutcome]],
    retries: Mapping[str, int] | None = None,
    spend: Mapping[str, ArmSpend] | None = None,
    scores: Mapping[tuple[str, str], Sequence[float | None]] | None = None,
) -> SuiteReport:
    case_ids = [case.id for case in suite.cases]
    values = {
        arm.id: [_pass_values(outcomes[arm.id, case]) for case in case_ids] for arm in suite.arms
    }
    ranked = {
        arm: cells
        for arm, cells in values.items()
        if all(len(cell) == suite.attempts for cell in cells)
    }
    score_cells = {
        arm.id: [
            _case_scores(outcomes[arm.id, case], (scores or {}).get((arm.id, case)))
            for case in case_ids
        ]
        for arm in suite.arms
    }
    ranked_scores: dict[str, list[list[float]]] = {}
    for arm_id, cells in score_cells.items():
        if arm_id in ranked and all(
            len(cell) == suite.attempts and all(v is not None for v in cell) for cell in cells
        ):
            ranked_scores[arm_id] = [[float(v) for v in cell if v is not None] for cell in cells]
    rates = {arm: [sum(cell) / len(cell) for cell in cells] for arm, cells in ranked.items()}
    means = {arm: sum(cases) / len(cases) for arm, cases in rates.items()}
    leader = max(means, key=lambda arm: means[arm], default=None)
    clusters = _case_clusters(suite)
    enough_cases = len(clusters) >= MIN_INTERVAL_CASES
    samples = (
        _bootstrap_clusters(ranked, clusters, suite.resamples, suite.bootstrap_seed)
        if ranked and enough_cases
        else {}
    )
    score_samples = (
        _bootstrap_clusters(ranked_scores, clusters, suite.resamples, suite.bootstrap_seed + 1)
        if ranked_scores and enough_cases
        else {}
    )

    reports: list[ArmReport] = []
    for arm in suite.arms:
        cells = values[arm.id]
        all_outcomes = [outcomes[arm.id, case] for case in case_ids]
        comparison = (
            _compare_arms(arm.id, leader, means, values, samples, enough_cases)
            if leader is not None and arm.id in ranked and arm.id != leader
            else None
        )
        baseline_cmp = (
            _compare_arms(arm.id, suite.baseline_arm, means, values, samples, enough_cases)
            if suite.baseline_arm is not None
            and suite.baseline_arm in ranked
            and arm.id in ranked
            and arm.id != suite.baseline_arm
            else None
        )
        statistics_known = arm.id in ranked
        case_rate_map = (
            {case_ids[idx]: rates[arm.id][idx] for idx in range(len(case_ids))}
            if statistics_known
            else {}
        )
        reports.append(
            ArmReport(
                arm_id=arm.id,
                ranked=statistics_known,
                mean=means.get(arm.id),
                score=_score_mean(score_cells[arm.id]) if statistics_known else None,
                interval=_interval(samples[arm.id]) if arm.id in samples else None,
                score_interval=_interval(score_samples[arm.id])
                if arm.id in score_samples
                else None,
                crash_inclusive_mean=_crash_inclusive_mean(all_outcomes),
                pass_all=_cell_mean(cells, pass_all, suite.attempts) if statistics_known else None,
                pass_any=_cell_mean(cells, pass_any, suite.attempts) if statistics_known else None,
                rerun_flip=_flip_mean(cells) if statistics_known else None,
                counts=_counts(
                    (outcome for items in all_outcomes for outcome in items),
                    (retries or {}).get(arm.id, 0),
                ),
                versus_leader=comparison,
                versus_baseline=baseline_cmp,
                paired_deltas=_paired_deltas(suite, case_rate_map),
                spend=_with_rates(
                    (spend or {}).get(arm.id, ArmSpend()),
                    sum(sum(cell) for cell in cells),
                    sum(outcome != "missing" for items in all_outcomes for outcome in items),
                ),
                cases=[
                    CaseResult(
                        case_id=case,
                        passes=sum(cell),
                        scored=len(cell),
                        outcomes=list(items),
                        scores=case_scores,
                    )
                    for case, cell, items, case_scores in zip(
                        case_ids, cells, all_outcomes, score_cells[arm.id], strict=True
                    )
                ],
            )
        )
    return SuiteReport(
        suite_id=suite.id,
        attempts=suite.attempts,
        cases=len(case_ids),
        resamples=suite.resamples,
        bootstrap_seed=suite.bootstrap_seed,
        leader=leader,
        baseline_arm=suite.baseline_arm,
        complete=all(outcome in SCORED for items in outcomes.values() for outcome in items),
        arms=reports,
    )


def render_report(report: SuiteReport) -> str:
    headers = (
        "arm",
        "mean",
        "score",
        "95% interval",
        f"pass^{report.attempts}",
        "flip",
        "vs leader",
        "scored",
        "retries",
        "s/attempt",
        "$/pass",
    )
    rows = [headers]
    for arm in report.arms:
        rows.append(
            (
                arm.arm_id,
                _number(arm.mean),
                _number(arm.score),
                f"{_number(arm.interval[0])} to {_number(arm.interval[1])}"
                if arm.interval is not None
                else ("too few cases" if arm.ranked else "not ranked"),
                _number(arm.pass_all),
                _number(arm.rerun_flip),
                _versus(arm, report.leader),
                f"{_scored(arm.counts)} of {report.attempts * report.cases}",
                str(arm.counts.retries),
                _rate(arm.spend.seconds_per_attempt, 1),
                _rate(arm.spend.cost_per_pass, 4),
            )
        )
    widths = [max(len(row[index]) for row in rows) for index in range(len(headers))]
    return "\n".join(
        "  ".join(value.ljust(width) for value, width in zip(row, widths, strict=True)).rstrip()
        for row in rows
    )


def _scored(counts: OutcomeCounts) -> int:
    return counts.passed + counts.failed + counts.unknown


def _rate(value: float | None, digits: int) -> str:
    return "unknown" if value is None else f"{value:.{digits}f}"


def _number(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.3f}"


def _versus(arm: ArmReport, leader: str | None) -> str:
    if arm.arm_id == leader:
        return "leader"
    if arm.versus_leader is None:
        return "n/a"
    tied = arm.versus_leader.tied
    label = "no interval" if tied is None else "tied" if tied else "behind"
    return f"{label} {arm.versus_leader.difference:+.3f}"
