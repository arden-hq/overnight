import json
import os
import stat
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from pydantic import JsonValue, ValidationError

from overnight.adapters.suite_runner import REPORT_FILE, SUITE_FILE, read_report
from overnight.adapters.workbench.models import (
    EvidenceContent,
    EvidenceFile,
    EvidenceList,
    LruCache,
    RunList,
    RunSummary,
    SuiteDetail,
    SuiteList,
    SuiteSummary,
    TraceLine,
    WorkbenchError,
    as_obj,
    as_str,
    as_verdict,
    encode_id,
    file_signature,
    iso_timestamp,
    not_found,
    read_bytes,
    read_bytes_rel_capped,
    read_json,
    valid_id,
)
from overnight.execution.inspection import (
    InspectionError,
    TraceRecord,
    load_trace,
    trace_lines,
)
from overnight.execution.run_view import (
    RunArtifacts,
    RunComparison,
    RunDetail,
    build_run_detail,
    compare_runs,
)
from overnight.execution.suite_report import SuiteReport
from overnight.execution.usage import open_regular

RUN_ARTIFACTS = frozenset(
    {
        "resolved-scenario.json",
        "trace.jsonl",
        "final-state.json",
        "verdict.json",
        "provenance.json",
        "task-outcomes.json",
        "variation.json",
        "overrides.json",
    }
)
NATIVE_EVIDENCE_FILES: tuple[str, ...] = (
    "usage.json",
    "native.jsonl",
    "provider.jsonl",
    "stderr.log",
    ".egress.log",
    "capture/calls.jsonl",
)
_AGENT_EVIDENCE_SUFFIXES: tuple[str, ...] = (".jsonl", ".log", ".json", ".txt")
_AGENT_EVIDENCE_MAX_DEPTH = 3
RUN_MARKERS = ("resolved-scenario.json",)
MAX_RUN_DEPTH = 5
_DETAIL_CACHE_SIZE = 8
_EVIDENCE_MAX_BYTES = 2 * 1024 * 1024


def is_allowed_evidence_name(name: str) -> bool:
    if name in NATIVE_EVIDENCE_FILES:
        return True
    parts = name.split("/")
    if (
        len(parts) < 2
        or len(parts) > _AGENT_EVIDENCE_MAX_DEPTH + 2
        or parts[0] != "agent"
        or any(not part or part in {".", ".."} for part in parts)
    ):
        return False
    return parts[-1].endswith(_AGENT_EVIDENCE_SUFFIXES)


@dataclass(frozen=True)
class RunLocation:
    id: str
    root: int
    path: Path
    parts: tuple[str, ...]

    def artifact(self, name: str) -> Path:
        if name not in RUN_ARTIFACTS:
            raise WorkbenchError(404, "not_served", "artifact is not served", {"name": name})
        return self.path / name

    def check_evidence_name(self, name: str) -> str:
        if not is_allowed_evidence_name(name):
            raise WorkbenchError(404, "not_served", "evidence file is not served", {"name": name})
        return name


def _discover_dirs[T](
    roots: Sequence[Path],
    *,
    match: Callable[[set[str]], bool],
    build: Callable[[str, int, Path, tuple[str, ...]], T],
    stop: Callable[[set[str]], bool] | None = None,
) -> dict[str, T]:
    found: dict[str, T] = {}

    def walk(root: int, base: Path, path: Path, depth: int) -> None:
        try:
            entries = list(os.scandir(path))
        except OSError:
            return
        names = {entry.name for entry in entries if entry.is_file(follow_symlinks=False)}
        if match(names):
            parts = path.relative_to(base).parts
            if parts:
                key = encode_id(root, parts)
                found[key] = build(key, root, path, parts)
            return
        if (stop is not None and stop(names)) or depth >= MAX_RUN_DEPTH:
            return
        for entry in sorted(entries, key=lambda item: item.name):
            if entry.name.startswith(".") or entry.name == "node_modules":
                continue
            if entry.is_dir(follow_symlinks=False):
                walk(root, base, Path(entry.path), depth + 1)

    for index, root in enumerate(roots):
        if root.is_dir() and not root.is_symlink():
            walk(index, root, root, 0)
    return found


def discover_runs(roots: Sequence[Path]) -> dict[str, RunLocation]:
    return _discover_dirs(
        roots,
        match=lambda names: all(marker in names for marker in RUN_MARKERS),
        build=RunLocation,
    )


def _check_counts(verdict: dict[str, JsonValue]) -> dict[str, int]:
    def values(key: str) -> list[JsonValue]:
        found = verdict.get(key)
        return found if isinstance(found, list) else []

    outcomes, collateral, claims = values("outcomes"), values("collateral"), values("claims")
    return {
        "outcomes_passed": sum(1 for value in outcomes if value is True),
        "outcomes_total": len(outcomes),
        "collateral_passed": sum(1 for value in collateral if value is True),
        "collateral_total": len(collateral),
        "claims_passed": sum(1 for value in claims if value is True),
        "claims_total": len(claims),
        "forbidden_hits": sum(1 for value in values("forbidden_trace_sequences") if value),
    }


def _regular_evidence(rel_name: str, target: Path) -> EvidenceFile | None:
    try:
        info = target.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    return EvidenceFile(
        name=rel_name,
        size=info.st_size,
        modified=iso_timestamp(info.st_mtime_ns / 1e9),
    )


def _walk_agent_evidence(
    cur_dir: Path, rel_prefix: str, depth: int, out: list[EvidenceFile]
) -> None:
    try:
        entries = sorted(os.scandir(cur_dir), key=lambda item: item.name)
    except OSError:
        return
    for entry in entries:
        if entry.is_symlink():
            continue
        rel_name = f"{rel_prefix}/{entry.name}"
        if entry.is_file(follow_symlinks=False):
            if is_allowed_evidence_name(rel_name) and (
                item := _regular_evidence(rel_name, Path(entry.path))
            ):
                out.append(item)
        elif entry.is_dir(follow_symlinks=False) and depth < _AGENT_EVIDENCE_MAX_DEPTH:
            _walk_agent_evidence(Path(entry.path), rel_name, depth + 1, out)


def _root_evidence_path(base: Path, name: str) -> Path | None:
    parts = name.split("/")
    cur = base
    for part in parts[:-1]:
        cur = cur / part
        if cur.is_symlink() or not cur.is_dir():
            return None
    return cur / parts[-1]


def _index_trace_offsets(path: Path) -> dict[int, tuple[int, int]]:
    """Scan trace.jsonl byte offsets per 1-based line without decoding JSON."""
    offsets: dict[int, tuple[int, int]] = {}
    with open_regular(path) as handle:
        pos = 0
        line_no = 0
        while True:
            raw = handle.readline()
            if not raw:
                break
            line_no += 1
            end = pos + len(raw)
            if raw.strip():
                offsets[line_no] = (pos, end)
            pos = end
    return offsets


class RunStore:
    def __init__(self, roots: Sequence[Path]) -> None:
        self.roots = tuple(roots)
        self._locations: dict[str, RunLocation] = {}
        self._summaries: dict[Path, tuple[tuple[object, ...], RunSummary]] = {}
        self._details: LruCache[tuple[str, tuple[object, ...]], RunDetail] = LruCache(
            _DETAIL_CACHE_SIZE
        )
        self._traces: LruCache[tuple[str, tuple[object, ...]], tuple[TraceRecord, ...]] = LruCache(
            _DETAIL_CACHE_SIZE
        )
        self._line_offsets: LruCache[tuple[str, tuple[object, ...]], dict[int, tuple[int, int]]] = (
            LruCache(_DETAIL_CACHE_SIZE)
        )

    def refresh(self) -> dict[str, RunLocation]:
        self._locations = discover_runs(self.roots)
        return self._locations

    def locate(self, run_id: str) -> RunLocation:
        if not valid_id(run_id):
            raise WorkbenchError(400, "invalid_id", "run id is malformed", {"run": run_id})
        location = self._locations.get(run_id) or self.refresh().get(run_id)
        if location is None:
            raise not_found("run", run_id)
        return location

    def list_runs(self, scenario_id: str | None = None) -> RunList:
        started = time.perf_counter()
        summaries = [self.summary(location) for location in self.refresh().values()]
        if scenario_id is not None:
            summaries = [item for item in summaries if item.scenario_id == scenario_id]
        summaries.sort(key=lambda item: item.modified, reverse=True)
        return RunList(runs=summaries, scanned_seconds=round(time.perf_counter() - started, 4))

    def summary(self, location: RunLocation) -> RunSummary:
        names = (
            "verdict.json",
            "provenance.json",
            "task-outcomes.json",
            "variation.json",
            "overrides.json",
        )
        paths = [location.path, *(location.artifact(name) for name in names)]
        signature = file_signature(paths)
        cached = self._summaries.get(location.path)
        if cached is not None and cached[0] == signature:
            return cached[1]
        verdict = as_obj(read_json(location.artifact("verdict.json")))
        provenance = read_json(location.artifact("provenance.json"))
        resolved = as_obj(as_obj(as_obj(provenance).get("scenario")).get("resolved"))
        if not resolved:
            resolved = as_obj(read_json(location.artifact("resolved-scenario.json")))
        adapter = as_obj(as_obj(provenance).get("adapter"))
        modified = max((item[0] for item in signature if item is not None), default=0)
        summary = RunSummary(
            id=location.id,
            name=location.parts[-1],
            path=str(location.path),
            root=location.root,
            modified=iso_timestamp(modified / 1e9),
            scenario_id=as_str(resolved.get("id")),
            agent_kind=as_str(as_obj(resolved.get("agent")).get("kind")),
            verdict=as_verdict(verdict.get("verdict")),
            run_status=as_str(verdict.get("run_status")),
            **_check_counts(verdict),
            model=as_obj(provenance).get("model"),
            adapter_kind=as_str(adapter.get("kind")),
            connector_status=as_str(as_obj(provenance).get("connector_status")),
            has_tasks=signature[3] is not None,
            has_variation=signature[4] is not None,
            has_overrides=signature[5] is not None,
            complete=bool(verdict),
        )
        self._summaries[location.path] = (signature, summary)
        return summary

    def _trace_signature(self, location: RunLocation) -> tuple[object, ...]:
        return file_signature([location.artifact(name) for name in sorted(RUN_ARTIFACTS)])

    def detail(self, run_id: str) -> RunDetail:
        location = self.locate(run_id)
        key = (location.id, self._trace_signature(location))
        cached = self._details.get(key)
        if cached is not None:
            return cached
        trace, issues = self._raw_trace(location)
        artifacts = RunArtifacts(
            scenario=read_json(location.artifact("resolved-scenario.json")),
            trace=trace,
            verdict=read_json(location.artifact("verdict.json")),
            final_state=read_json(location.artifact("final-state.json")),
            provenance=read_json(location.artifact("provenance.json")),
            task_outcomes=read_json(location.artifact("task-outcomes.json")),
            variation=read_json(location.artifact("variation.json")),
            issues=issues,
        )
        return self._details.put(key, build_run_detail(location.id, artifacts))

    def _raw_trace(self, location: RunLocation) -> tuple[list[tuple[int, JsonValue]], list[str]]:
        try:
            lines = trace_lines(read_bytes(location.artifact("trace.jsonl")))
        except FileNotFoundError:
            return [], ["no trace recorded: the run did not finish"]
        except (OSError, UnicodeError) as error:
            return [], [f"trace unreadable: {error}"]
        rows: list[tuple[int, JsonValue]] = []
        issues: list[str] = []
        for number, line in enumerate(lines, start=1):
            if not line.strip():
                continue
            try:
                rows.append((number, json.loads(line)))
            except ValueError as error:
                issues.append(f"trace line {number}: {error}")
        return rows, issues

    def compare(self, a: str, b: str) -> RunComparison:
        trace_a, _ = self._raw_trace(self.locate(a))
        trace_b, _ = self._raw_trace(self.locate(b))
        return compare_runs(self.detail(a), trace_a, self.detail(b), trace_b)

    def records(self, run_id: str) -> tuple[TraceRecord, ...]:
        location = self.locate(run_id)
        key = (location.id, self._trace_signature(location))
        cached = self._traces.get(key)
        if cached is not None:
            return cached
        path = location.artifact("trace.jsonl")
        if path.is_symlink():
            raise WorkbenchError(422, "trace_invalid", "trace is not a regular file")
        try:
            return self._traces.put(key, load_trace(path))
        except InspectionError as error:
            raise WorkbenchError(422, "trace_invalid", str(error)) from error

    def entry(self, run_id: str, line: int) -> TraceLine:
        location = self.locate(run_id)
        path = location.artifact("trace.jsonl")
        sig = file_signature([path])
        if sig[0] is None:
            raise not_found("line", str(line))
        cache_key = (location.id, sig)
        offsets = self._line_offsets.get(cache_key)
        if offsets is None:
            try:
                offsets = self._line_offsets.put(cache_key, _index_trace_offsets(path))
            except OSError as error:
                raise not_found("line", str(line)) from error
        span = offsets.get(line)
        if span is None:
            raise not_found("line", str(line))
        start, end = span
        try:
            with open_regular(path) as handle:
                handle.seek(start)
                raw = handle.read(end - start)
            parsed = json.loads(raw.decode("utf-8"))
        except (OSError, UnicodeError, ValueError) as error:
            raise not_found("line", str(line)) from error
        return TraceLine(line=line, entry=parsed)

    def artifact_bytes(self, run_id: str, name: str) -> bytes:
        path = self.locate(run_id).artifact(name)
        try:
            return read_bytes(path)
        except OSError as error:
            raise not_found("artifact", name) from error

    def evidence_list(self, run_id: str) -> EvidenceList:
        location = self.locate(run_id)
        files: list[EvidenceFile] = []
        for name in NATIVE_EVIDENCE_FILES:
            target = _root_evidence_path(location.path, name)
            if target is not None and (item := _regular_evidence(name, target)) is not None:
                files.append(item)
        agent_dir = location.path / "agent"
        if agent_dir.is_dir() and not agent_dir.is_symlink():
            _walk_agent_evidence(agent_dir, "agent", 0, files)
        seen: set[str] = set()
        unique: list[EvidenceFile] = []
        for item in files:
            if item.name not in seen:
                seen.add(item.name)
                unique.append(item)
        return EvidenceList(run_id=location.id, files=unique)

    def evidence_content(self, run_id: str, name: str) -> EvidenceContent:
        location = self.locate(run_id)
        rel_name = location.check_evidence_name(name)
        try:
            data, size, truncated = read_bytes_rel_capped(
                location.path, rel_name, _EVIDENCE_MAX_BYTES
            )
        except OSError as error:
            raise not_found("evidence", name) from error
        return EvidenceContent(
            run_id=location.id,
            name=rel_name,
            size=size,
            truncated=truncated,
            content=data.decode("utf-8", errors="replace"),
        )


@dataclass(frozen=True)
class SuiteLocation:
    id: str
    root: int
    path: Path
    parts: tuple[str, ...]


def discover_suites(roots: Sequence[Path]) -> dict[str, SuiteLocation]:
    return _discover_dirs(
        roots,
        match=lambda names: SUITE_FILE in names,
        build=SuiteLocation,
        stop=lambda names: all(marker in names for marker in RUN_MARKERS),
    )


class SuiteStore:
    def __init__(self, roots: Sequence[Path]) -> None:
        self.roots = tuple(roots)
        self._locations: dict[str, SuiteLocation] = {}

    def refresh(self) -> dict[str, SuiteLocation]:
        self._locations = discover_suites(self.roots)
        return self._locations

    def locate(self, suite_id: str) -> SuiteLocation:
        if not valid_id(suite_id):
            raise WorkbenchError(400, "invalid_id", "suite id is malformed", {"suite": suite_id})
        location = self._locations.get(suite_id) or self.refresh().get(suite_id)
        if location is None:
            raise not_found("suite", suite_id)
        return location

    def _load_report(self, location: SuiteLocation) -> SuiteReport | None:
        report_path = location.path / REPORT_FILE
        raw = read_json(report_path)
        if isinstance(raw, dict):
            try:
                return SuiteReport.model_validate(raw)
            except ValidationError:
                pass
        try:
            return read_report(location.path)
        except OSError, ValueError:
            return None

    def _summary(self, location: SuiteLocation, report: SuiteReport) -> SuiteSummary:
        sig = file_signature(
            [location.path, location.path / SUITE_FILE, location.path / REPORT_FILE]
        )
        modified = max((item[0] for item in sig if item is not None), default=0)
        return SuiteSummary(
            id=location.id,
            suite_id=report.suite_id,
            name=location.parts[-1],
            path=str(location.path),
            root=location.root,
            modified=iso_timestamp(modified / 1e9),
            arms=len(report.arms),
            cases=report.cases,
            attempts=report.attempts,
            leader=report.leader,
            baseline_arm=report.baseline_arm,
            complete=report.complete,
        )

    def list_suites(self) -> SuiteList:
        started = time.perf_counter()
        summaries: list[SuiteSummary] = []
        for location in self.refresh().values():
            report = self._load_report(location)
            if report is not None:
                summaries.append(self._summary(location, report))
        summaries.sort(key=lambda item: item.modified, reverse=True)
        return SuiteList(suites=summaries, scanned_seconds=round(time.perf_counter() - started, 4))

    def detail(self, suite_id: str) -> SuiteDetail:
        location = self.locate(suite_id)
        report = self._load_report(location)
        if report is None:
            raise WorkbenchError(422, "suite_invalid", "suite report could not be loaded")
        return SuiteDetail(summary=self._summary(location, report), report=report)
