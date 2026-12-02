from collections.abc import Sequence
from pathlib import Path

from overnight_rollout_client import Case, check_split, has_persona, load_family_cases

__all__ = ["Case", "check_split", "family_cases", "has_persona"]


def family_cases(
    python: str,
    family: str | Path | Sequence[str | Path],
    held_out: Sequence[str | Path],
) -> list[Case]:
    return load_family_cases(python, family, held_out)
