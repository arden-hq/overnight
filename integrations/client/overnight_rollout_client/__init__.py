"""Shared stdlib-only client for Overnight rollout workers and family split manifests.

Zero external dependencies and zero Overnight core imports, so Python 3.12-3.14 trainer
virtual environments (Verifiers, OpenEnv, Tinker, custom RL loops) share one canonical
implementation of:
- split-verified multi-family manifest loading with duplicate-ID rejection
- process-group SIGINT -> SIGKILL reaping (sync and async)
- unified rollout disposition / reward / failure admission
"""

import asyncio
import contextlib
import json
import os
import platform
import signal
import subprocess
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

INTERRUPT_GRACE_SECONDS = 20.0


def host_bind_address(*, contained: bool = False) -> str:
    """Host IP for trainer policy listeners so containers can reach them on Linux without 0.0.0.0."""
    explicit = os.environ.get("OVERNIGHT_HOST_BIND_IP", "").strip()
    if explicit:
        return explicit
    if not contained or platform.system() != "Linux":
        return "127.0.0.1"
    try:
        out = subprocess.check_output(
            ["docker", "network", "inspect", "bridge", "-f", "{{(index .IPAM.Config 0).Gateway}}"],
            stderr=subprocess.DEVNULL,
            timeout=5,
            text=True,
        ).strip()
        if out and out != "<no value>":
            return out
    except (OSError, subprocess.SubprocessError):
        pass
    return "127.0.0.1"


def overnight_python() -> str:
    return os.environ.get("OVERNIGHT_PYTHON", "")


def has_persona(scenario: dict[str, Any]) -> bool:
    operator = scenario.get("operator")
    return isinstance(operator, dict) and isinstance(operator.get("persona"), dict)


@dataclass(frozen=True)
class Case:
    """One validated generated case. Its checks never reach the agent from here."""

    id: str
    family: str
    seed: int
    scenario: dict[str, Any]

    @property
    def has_persona(self) -> bool:
        return has_persona(self.scenario)


def normalize_families(families: str | Path | Sequence[str | Path]) -> list[Path]:
    if isinstance(families, (str, Path)):
        return [Path(families)]
    paths = [Path(item) for item in families]
    if not paths:
        raise ValueError("at least one generated family folder is required")
    return paths


def _run_split(
    python: str,
    families: str | Path | Sequence[str | Path],
    held_out: Sequence[str | Path],
    *,
    manifest: bool,
) -> tuple[list[Path], str]:
    if not python:
        raise ValueError("set OVERNIGHT_PYTHON or `python` to Overnight's interpreter")
    folders = normalize_families(families)
    command = [python, "-m", "overnight.families.split"]
    if manifest:
        command.append("--manifest")
    command.extend(str(folder) for folder in folders)
    for folder in held_out:
        command += ["--held-out", str(folder)]
    done = subprocess.run(command, capture_output=True, text=True, check=False)
    if done.returncode != 0:
        raise ValueError(
            f"split check failed for {', '.join(str(f) for f in folders)}:\n"
            f"{done.stderr or done.stdout}"
        )
    return folders, done.stdout


def check_split(
    python: str,
    families: str | Path | Sequence[str | Path],
    held_out: Sequence[str | Path] = (),
) -> None:
    _run_split(python, families, held_out, manifest=False)


def load_family_cases(
    python: str,
    families: str | Path | Sequence[str | Path],
    held_out: Sequence[str | Path] = (),
) -> list[Case]:
    """Verify split against held-out sets and load deduplicated cases across one or more families."""
    folders, stdout = _run_split(python, families, held_out, manifest=True)
    payload = json.loads(stdout)
    raw_cases = payload.get("cases")
    if not isinstance(raw_cases, list) or not raw_cases:
        raise ValueError(f"no cases found in {', '.join(str(f) for f in folders)}")
    cases: list[Case] = []
    seen: set[str] = set()
    for entry in raw_cases:
        case_id = str(entry["id"])
        if case_id in seen:
            raise ValueError(f"duplicate case id {case_id!r}")
        seen.add(case_id)
        cases.append(
            Case(
                id=case_id,
                family=str(entry["family"]),
                seed=int(entry["seed"]),
                scenario=entry["scenario"],
            )
        )
    return cases


def build_worker_command(
    python: str,
    root: Path,
    *,
    pass_env: Iterable[str] = (),
    keep: bool = False,
) -> list[str]:
    command = [python, "-m", "overnight.adapters.rollout", "--root", str(root), "--clean-env"]
    for name in pass_env:
        command += ["--pass-env", name]
    if keep:
        command.append("--keep")
    return command


@dataclass(frozen=True)
class RolloutOutcome:
    disposition: str
    reward: float
    passed: bool
    agent_failure: bool
    result: dict[str, Any]


def parse_rollout_result(
    result: dict[str, Any],
    error_cls: type[Exception] = RuntimeError,
) -> RolloutOutcome:
    """Interpret one `overnight.adapters.rollout` JSON reply uniformly across trainers."""
    if "error" in result:
        raise error_cls(f"Overnight refused the episode: {result['error']}")
    failure = result.get("failure")
    verdict = str(result.get("verdict", ""))
    passed = verdict == "passed"
    disposition = result.get("disposition")
    if disposition == "agent_failure" or (
        failure is not None and isinstance(failure, dict) and failure.get("kind") == "agent"
    ):
        return RolloutOutcome(
            disposition="agent_failure",
            reward=0.0,
            passed=False,
            agent_failure=True,
            result=result,
        )
    if disposition == "unscorable" or failure is not None:
        raise error_cls(f"Overnight infrastructure failure: {failure}")
    raw_reward = result.get("reward") if "reward" in result else result.get("score")
    if raw_reward is None:
        raise error_cls(f"Overnight returned no score (verdict {verdict})")
    return RolloutOutcome(
        disposition="graded",
        reward=float(raw_reward),
        passed=passed,
        agent_failure=False,
        result=result,
    )


def interrupt_then_kill_group_sync(
    process: subprocess.Popen[bytes],
    *,
    grace: float = INTERRUPT_GRACE_SECONDS,
    drain_pipes: bool = False,
) -> None:
    if process.poll() is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        process.send_signal(signal.SIGINT)
    finish = process.communicate if drain_pipes else process.wait
    try:
        finish(timeout=grace)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        finish()


async def interrupt_then_kill_group_async(
    process: asyncio.subprocess.Process,
    *,
    grace: float = INTERRUPT_GRACE_SECONDS,
) -> None:
    if process.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        process.send_signal(signal.SIGINT)
    try:
        await asyncio.wait_for(process.wait(), grace)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        await process.wait()
