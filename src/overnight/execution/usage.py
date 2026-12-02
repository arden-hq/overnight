import errno
import math
import os
import stat
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import BinaryIO

from pydantic import BaseModel, ConfigDict, Field, ValidationError

MAX_USAGE_BYTES = 1_048_576


class ProcessUsage(BaseModel):
    """Totals for one agent process or a whole run."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    calls: int | None = Field(default=None, ge=0)
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    cost_usd: float | None = Field(default=None, ge=0, allow_inf_nan=False)

    def plus(self, other: "ProcessUsage") -> "ProcessUsage":
        return ProcessUsage(
            calls=_sum(self.calls, other.calls),
            input_tokens=_sum(self.input_tokens, other.input_tokens),
            output_tokens=_sum(self.output_tokens, other.output_tokens),
            cost_usd=_sum(self.cost_usd, other.cost_usd),
        )


def _sum[T: (int, float)](left: T | None, right: T | None) -> T | None:
    if left is None or right is None:
        return None
    total = left + right
    return None if total == math.inf else total


def usage_path(provenance_path: Path) -> Path:
    return provenance_path.with_suffix(".usage.json")


def capture_path(provenance_path: Path) -> Path:
    return provenance_path.with_suffix(".capture.jsonl")


UNMEASURED = ProcessUsage()
NO_CALLS = ProcessUsage(calls=0, input_tokens=0, output_tokens=0, cost_usd=0.0)


def text_request_cost_bound(
    *, request_bytes: int, max_output_tokens: int, input_rate: float, output_rate: float
) -> float:
    """Budget one token per request byte plus a margin for provider message framing."""
    framing_tokens = 4096
    return (
        (request_bytes + framing_tokens) * input_rate + max_output_tokens * output_rate
    ) / 1_000_000


def readable(**values: object) -> dict[str, object]:
    kept: dict[str, object] = {}
    for name, value in values.items():
        try:
            ProcessUsage.model_validate({name: value})
        except ValidationError:
            continue
        kept[name] = value
    return kept


def total_usage(usages: Iterable[ProcessUsage]) -> ProcessUsage:
    usages = list(usages)
    if not usages:
        return UNMEASURED
    total = usages[0]
    for usage in usages[1:]:
        total = total.plus(usage)
    return total


def open_regular(path: Path) -> BinaryIO:
    """Open an existing regular file without following symlinks or blocking on FIFOs."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "not a regular file", str(path))
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def read_regular_bytes(path: Path, max_bytes: int) -> bytes:
    with open_regular(path) as handle:
        data = handle.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(f"file exceeds {max_bytes} byte limit")
    return data


def read_usage(provenance_paths: Sequence[Path]) -> ProcessUsage:
    usages: list[ProcessUsage] = []
    for path in provenance_paths:
        try:
            usages.append(
                ProcessUsage.model_validate_json(
                    read_regular_bytes(usage_path(path), MAX_USAGE_BYTES)
                )
            )
        except OSError, ValueError:
            usages.append(UNMEASURED)
    return total_usage(usages)
