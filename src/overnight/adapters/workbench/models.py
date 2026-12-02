import json
import os
import re
import stat
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from pydantic import BaseModel, JsonValue

from overnight.domain.vocabulary import Verdict
from overnight.execution.inspection import TraceQueryResult
from overnight.execution.qa import ScenarioQa
from overnight.execution.run_view import (
    ApiModel,
    RunComparison,
    RunDetail,
    ScenarioCheckSet,
    ServiceView,
    parse_verdict,
)
from overnight.execution.suite_report import SuiteReport
from overnight.execution.usage import open_regular

_ID_PATTERN = re.compile(r"^[A-Za-z0-9._%-]+(~[A-Za-z0-9._%-]+)*$")
_ROOT_SEGMENT = re.compile(r"^r\d+$")


class ApiError(ApiModel):
    code: str
    message: str
    details: JsonValue = None


type OperationState = Literal["running", "finished", "failed", "stopped"]


class RunOperation(ApiModel):
    """One `overnight run` process. ``finished`` means the run wrote a verdict, whatever it says."""

    id: str
    scenario: str
    scenario_id: str | None
    run_id: str | None
    out: str
    command: list[str]
    state: OperationState
    stop_requested: bool
    exit_code: int | None
    started: str
    ended: str | None
    stdout_tail: str
    stderr_tail: str


class StatusResponse(ApiModel):
    service: str
    version: str
    runs_roots: list[str]
    scenarios_roots: list[str]
    allow_live: bool
    operation: RunOperation | None


class ScenarioValidation(ApiModel):
    valid: bool
    scenario_id: str
    seed: int


class RunRef(ApiModel):
    id: str
    verdict: Verdict | None
    modified: str


class RunSummary(ApiModel):
    id: str
    name: str
    path: str
    root: int
    modified: str
    scenario_id: str | None
    agent_kind: str | None
    verdict: Verdict | None
    run_status: str | None
    outcomes_passed: int
    outcomes_total: int
    collateral_passed: int
    collateral_total: int
    claims_passed: int
    claims_total: int
    forbidden_hits: int
    model: JsonValue
    adapter_kind: str | None
    connector_status: str | None
    has_tasks: bool
    has_variation: bool
    has_overrides: bool
    complete: bool


class RunList(ApiModel):
    runs: list[RunSummary]
    scanned_seconds: float


class ScenarioSummary(ApiModel):
    id: str
    scenario_id: str | None
    path: str
    valid: bool
    error: str | None
    agent_kind: str | None
    run_blocker: str | None
    task_count: int
    service_kinds: list[str]
    people: int
    check_counts: dict[str, int]
    etag: str
    last_run: RunRef | None


class ScenarioList(ApiModel):
    scenarios: list[ScenarioSummary]


class ScenarioDetail(ApiModel):
    summary: ScenarioSummary
    scenario: JsonValue
    services: list[ServiceView]
    checks: ScenarioCheckSet


class TraceLine(ApiModel):
    line: int
    entry: JsonValue


class SuiteSummary(ApiModel):
    id: str
    suite_id: str
    name: str
    path: str
    root: int
    modified: str
    arms: int
    cases: int
    attempts: int
    leader: str | None
    baseline_arm: str | None
    complete: bool


class SuiteList(ApiModel):
    suites: list[SuiteSummary]
    scanned_seconds: float


class SuiteDetail(ApiModel):
    summary: SuiteSummary
    report: SuiteReport


class FamilySummary(ApiModel):
    id: str


class FamilyList(ApiModel):
    families: list[FamilySummary]


class EvidenceFile(ApiModel):
    name: str
    size: int
    modified: str


class EvidenceList(ApiModel):
    run_id: str
    files: list[EvidenceFile]


class EvidenceContent(ApiModel):
    run_id: str
    name: str
    size: int
    truncated: bool
    content: str


RESPONSE_MODELS: tuple[type[BaseModel], ...] = (
    ApiError,
    StatusResponse,
    RunList,
    RunSummary,
    RunDetail,
    ScenarioList,
    ScenarioDetail,
    TraceLine,
    TraceQueryResult,
    ScenarioValidation,
    ScenarioQa,
    RunOperation,
    RunComparison,
    SuiteSummary,
    SuiteList,
    SuiteDetail,
    FamilySummary,
    FamilyList,
    EvidenceFile,
    EvidenceList,
    EvidenceContent,
)


@dataclass(frozen=True)
class WorkbenchConfig:
    runs_roots: Sequence[Path]
    scenarios_roots: Sequence[Path]
    allow_live: bool = False
    version: str = "0.1.0"


class WorkbenchError(Exception):
    def __init__(self, status: int, code: str, message: str, details: JsonValue = None) -> None:
        super().__init__(message)
        self.status = status
        self.error = ApiError(code=code, message=message, details=details)


def not_found(what: str, key: str) -> WorkbenchError:
    return WorkbenchError(404, "not_found", f"unknown {what}", {what: key})


def read_bytes(path: Path) -> bytes:
    with open_regular(path) as handle:
        return handle.read()


def read_json(path: Path) -> JsonValue:
    try:
        return json.loads(read_bytes(path))
    except FileNotFoundError:
        return None
    except OSError, ValueError:
        return None


def file_signature(paths: Sequence[Path]) -> tuple[tuple[int, int] | None, ...]:
    signature: list[tuple[int, int] | None] = []
    for path in paths:
        try:
            info = path.lstat()
        except OSError:
            signature.append(None)
            continue
        signature.append((info.st_mtime_ns, info.st_size))
    return tuple(signature)


def iso_timestamp(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, UTC).isoformat().replace("+00:00", "Z")


def open_regular_rel(root: Path, rel_path: str) -> int:
    """Open a regular file relative to root using descriptor-relative O_NOFOLLOW opens."""
    parts = [part for part in rel_path.split("/") if part]
    if not parts or any(part in {".", ".."} for part in parts):
        raise OSError("invalid relative path")
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW
    file_flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
    dir_fd = os.open(root, dir_flags)
    try:
        for segment in parts[:-1]:
            next_fd = os.open(segment, dir_flags, dir_fd=dir_fd)
            os.close(dir_fd)
            dir_fd = next_fd
        fd = os.open(parts[-1], file_flags, dir_fd=dir_fd)
    finally:
        os.close(dir_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(f"{parts[-1]} is not a regular file")
    except BaseException:
        os.close(fd)
        raise
    return fd


def read_bytes_rel_capped(root: Path, rel_path: str, max_bytes: int) -> tuple[bytes, int, bool]:
    fd = open_regular_rel(root, rel_path)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        data = handle.read(max_bytes + 1)
        truncated = len(data) > max_bytes
        if truncated:
            data = data[:max_bytes]
        return data, info.st_size, truncated


def encode_id(root: int, parts: Sequence[str], *, plain_root: bool = False) -> str:
    """Encode a root index and relative path segments into a collision-free URL-safe key."""
    encoded = [quote(part, safe="-._").replace("~", "%7E") for part in parts]
    if plain_root:
        if root == 0 and not (encoded and _ROOT_SEGMENT.fullmatch(encoded[0])):
            return "~".join(encoded)
        return "~".join([f"r{root}", *encoded])
    return "~".join([str(root), *encoded])


def valid_id(key: str) -> bool:
    return bool(_ID_PATTERN.fullmatch(key)) and ".." not in key.split("~")


def as_obj(value: JsonValue) -> dict[str, JsonValue]:
    return value if isinstance(value, dict) else {}


def as_str(value: JsonValue) -> str | None:
    return value if isinstance(value, str) else None


as_verdict = parse_verdict


class LruCache[K, V]:
    def __init__(self, size: int) -> None:
        self.size = size
        self.items: OrderedDict[K, V] = OrderedDict()

    def get(self, key: K) -> V | None:
        value = self.items.get(key)
        if value is not None:
            self.items.move_to_end(key)
        return value

    def put(self, key: K, value: V) -> V:
        self.items[key] = value
        self.items.move_to_end(key)
        while len(self.items) > self.size:
            self.items.popitem(last=False)
        return value
