from collections.abc import Sequence
from pathlib import Path

from overnight_rollout_client import (
    Case,
    check_split,
    load_family_cases,
    overnight_python,
)

__all__ = ["Case", "check_split", "family_cases", "overnight_python"]


def family_cases(
    python: str,
    family: str | Path | Sequence[str | Path],
    held_out: Sequence[str | Path],
) -> dict[str, Case]:
    cases = load_family_cases(python, family, held_out)
    return {case.id: case for case in cases}
