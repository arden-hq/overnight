import hashlib
import json
import os
import stat
import tempfile
import threading
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import JsonValue, ValidationError

from overnight.adapters.workbench.models import (
    RunRef,
    ScenarioSummary,
    ScenarioValidation,
    WorkbenchConfig,
    WorkbenchError,
    as_obj,
    as_str,
    encode_id,
    file_signature,
    not_found,
    read_bytes,
    valid_id,
)
from overnight.domain.contracts import ScenarioError
from overnight.execution.run_view import LAYERS
from overnight.execution.scenario import resolve_scenario

MAX_SCENARIO_DEPTH = 3
SKIPPED_SCENARIO_DIRS = frozenset({"fixtures", "adapters", "__pycache__", "node_modules"})
SCENARIO_KEYS = frozenset({"id", "agent", "services", "checks"})
OFFLINE_AGENT_KINDS = frozenset({"scripted"})
SAVE_LOCK = threading.Lock()


@dataclass(frozen=True)
class ScenarioLocation:
    id: str
    path: Path


def discover_scenarios(roots: Sequence[Path]) -> dict[str, ScenarioLocation]:
    found: dict[str, ScenarioLocation] = {}

    def walk(root: int, base: Path, path: Path, depth: int) -> None:
        try:
            entries = sorted(os.scandir(path), key=lambda item: item.name)
        except OSError:
            return
        for entry in entries:
            if entry.name.startswith("."):
                continue
            if entry.is_dir(follow_symlinks=False):
                if depth < MAX_SCENARIO_DEPTH and entry.name not in SKIPPED_SCENARIO_DIRS:
                    walk(root, base, Path(entry.path), depth + 1)
            elif entry.is_file(follow_symlinks=False) and entry.name.endswith(".json"):
                parts = Path(entry.path).relative_to(base).with_suffix("").parts
                key = encode_id(root, parts, plain_root=True)
                found[key] = ScenarioLocation(key, Path(entry.path))

    for index, root in enumerate(roots):
        if root.is_dir() and not root.is_symlink():
            walk(index, root, root, 0)
    return found


@dataclass
class ScenarioEntry:
    signature: tuple[object, ...]
    document: JsonValue
    etag: str
    valid: bool
    error: str | None

    @property
    def scenario_id(self) -> str | None:
        return as_str(as_obj(self.document).get("id"))


@dataclass
class ScenarioStore:
    roots: Sequence[Path]
    _entries: dict[Path, ScenarioEntry] = field(default_factory=dict)

    def _load(self, location: ScenarioLocation) -> ScenarioEntry | None:
        signature = file_signature([location.path])
        cached = self._entries.get(location.path)
        if cached is not None and cached.signature == signature:
            return cached
        try:
            raw = read_bytes(location.path)
            document = json.loads(raw)
        except OSError, ValueError:
            return None
        if not isinstance(document, dict) or not SCENARIO_KEYS <= document.keys():
            return None
        try:
            resolve_scenario(document)
            valid, error = True, None
        except ValueError as problem:
            valid, error = False, str(problem)
        entry = ScenarioEntry(signature, document, hashlib.sha256(raw).hexdigest(), valid, error)
        self._entries[location.path] = entry
        return entry

    def scenarios(self) -> Iterator[tuple[ScenarioLocation, ScenarioEntry]]:
        for location in discover_scenarios(self.roots).values():
            entry = self._load(location)
            if entry is not None:
                yield location, entry

    def find(self, scenario_key: str) -> tuple[ScenarioLocation, ScenarioEntry]:
        if not valid_id(scenario_key):
            raise WorkbenchError(
                400, "invalid_id", "scenario id is malformed", {"scenario": scenario_key}
            )
        for location, entry in self.scenarios():
            if location.id == scenario_key:
                return location, entry
        raise not_found("scenario", scenario_key)

    def save(
        self, scenario_key: str, document: dict[str, JsonValue], if_match: str
    ) -> tuple[ScenarioLocation, ScenarioEntry]:
        location, _ = self.find(scenario_key)
        with SAVE_LOCK:
            try:
                raw = read_bytes(location.path)
            except OSError as error:
                raise not_found("scenario", scenario_key) from error
            current = hashlib.sha256(raw).hexdigest()
            if if_match != current:
                raise WorkbenchError(
                    409,
                    "stale_etag",
                    "the scenario file changed since it was read",
                    {"etag": current},
                )
            check_scenario(document)
            content = scenario_bytes(document, json.loads(raw))
            if content != raw:
                _replace_file(location.path, content)
        entry = self._load(location)
        if entry is None:
            raise WorkbenchError(500, "save_failed", "saved scenario could not be read back")
        return location, entry


def check_scenario(document: JsonValue) -> ScenarioValidation:
    if not isinstance(document, dict):
        raise WorkbenchError(422, "invalid_scenario", "scenario must be a JSON object")
    try:
        resolved = resolve_scenario(document)
    except ScenarioError as error:
        raise WorkbenchError(422, "invalid_scenario", *_scenario_problem(error)) from error
    return ScenarioValidation(valid=True, scenario_id=resolved.config.id, seed=resolved.config.seed)


def _scenario_problem(error: ScenarioError) -> tuple[str, JsonValue]:
    cause = error.__cause__
    if isinstance(cause, ValidationError):
        problems = [
            f"{'.'.join(str(part) for part in item['loc']) or 'scenario'}: {item['msg']}"
            for item in cause.errors(include_url=False)
        ]
        return problems[0], {"error": "\n".join(problems)}
    message = str(error) or "invalid scenario"
    return message.splitlines()[0], {"error": message}


def _align(new: JsonValue, old: JsonValue) -> JsonValue:
    if isinstance(new, dict) and isinstance(old, dict):
        keys = [key for key in old if key in new] + [key for key in new if key not in old]
        return {key: _align(new[key], old.get(key)) for key in keys}
    if isinstance(new, list) and isinstance(old, list):
        return [_align(item, old[i] if i < len(old) else None) for i, item in enumerate(new)]
    if type(new) is int and type(old) is float and new == old:
        return old
    return new


def scenario_bytes(document: JsonValue, previous: JsonValue = None) -> bytes:
    aligned = _align(document, previous)
    return (json.dumps(aligned, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode()


def _replace_file(path: Path, content: bytes) -> None:
    mode = stat.S_IMODE(path.stat().st_mode)
    descriptor, temporary = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fchmod(handle.fileno(), mode)
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def live_refusal(document: JsonValue, *, allow_live: bool) -> str | None:
    fields = as_obj(document)
    kind = as_str(as_obj(fields.get("agent")).get("kind"))
    persona = as_obj(fields.get("operator")).get("persona") is not None
    if allow_live or (kind in OFFLINE_AGENT_KINDS and not persona):
        return None
    reason = "Persona operators" if persona else f"{kind or 'This kind of'} agents"
    return f"{reason} need overnight serve --allow-live"


def scenario_summary(
    location: ScenarioLocation,
    entry: ScenarioEntry,
    last_run: RunRef | None,
    config: WorkbenchConfig,
) -> ScenarioSummary:
    document = as_obj(entry.document)
    checks = as_obj(document.get("checks"))
    actors = document.get("actors")
    services = document.get("services")
    tasks = document.get("tasks")
    return ScenarioSummary(
        id=location.id,
        scenario_id=as_str(document.get("id")),
        path=str(location.path),
        valid=entry.valid,
        error=entry.error,
        agent_kind=as_str(as_obj(document.get("agent")).get("kind")),
        run_blocker=(
            "The scenario file is invalid"
            if not entry.valid
            else "The server has no runs root to write to"
            if not config.runs_roots
            else live_refusal(document, allow_live=config.allow_live)
        ),
        task_count=len(tasks) if isinstance(tasks, list) else 0,
        service_kinds=sorted(
            {kind for item in services if (kind := as_str(as_obj(item).get("kind")))}
            if isinstance(services, list)
            else set()
        ),
        people=sum(1 for item in actors if as_obj(item).get("role") == "person")
        if isinstance(actors, list)
        else 0,
        check_counts={
            key: len(value) if isinstance(value := checks.get(key), list) else 0
            for _, key, _ in LAYERS
        },
        etag=entry.etag,
        last_run=last_run,
    )
