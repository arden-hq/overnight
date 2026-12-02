from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from pydantic import JsonValue

from overnight.domain.contracts import Actor, Event, Fact, Invocation, JsonObject
from overnight.domain.immutable import FrozenJson
from overnight.domain.values import text_equal
from overnight.domain.vocabulary import NotificationKind, ResultStatus


def json_equal(left: object, right: object) -> bool:
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is bool and type(right) is bool and left == right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return left == right
    if isinstance(left, str) and isinstance(right, str):
        return text_equal(left, right)
    if isinstance(left, Mapping):
        if not isinstance(right, Mapping):
            return False
        if left.keys() != right.keys():
            return False
        return all(json_equal(left[key], right[key]) for key in left)
    if isinstance(left, (list, tuple)):
        if not isinstance(right, (list, tuple)):
            return False
        if len(left) != len(right):
            return False
        for left_item, right_item in zip(left, right, strict=True):
            if not json_equal(left_item, right_item):
                return False
        return True
    return type(left) is type(right) and left == right


def _find_augmenting_path(
    start: int, adjacency: list[list[int]], matched_value: dict[int, int]
) -> tuple[int, int, dict[int, int]] | None:
    parent_pattern: dict[int, int] = {}
    queue = [start]
    visited_patterns = {start}
    cursor = 0
    while cursor < len(queue):
        p_idx = queue[cursor]
        cursor += 1
        for v_idx in adjacency[p_idx]:
            if v_idx not in matched_value:
                return p_idx, v_idx, parent_pattern
            next_p = matched_value[v_idx]
            if next_p not in visited_patterns:
                visited_patterns.add(next_p)
                parent_pattern[next_p] = p_idx
                queue.append(next_p)
    return None


def _distinct_list_matches(value: list | tuple, pattern: list | tuple) -> bool:
    if len(pattern) > len(value):
        return False
    if not pattern:
        return True
    adjacency = [
        [index for index, item in enumerate(value) if json_matches(item, expected)]
        for expected in pattern
    ]
    if any(not candidates for candidates in adjacency):
        return False

    matched_pattern: dict[int, int] = {}
    matched_value: dict[int, int] = {}
    for p_idx, candidates in enumerate(adjacency):
        for v_idx in candidates:
            if v_idx not in matched_value:
                matched_pattern[p_idx] = v_idx
                matched_value[v_idx] = p_idx
                break

    for start in range(len(pattern)):
        if start in matched_pattern:
            continue
        found = _find_augmenting_path(start, adjacency, matched_value)
        if found is None:
            return False
        cur_p, cur_v, parent_pattern = found
        while True:
            prev_v = matched_pattern.get(cur_p)
            matched_pattern[cur_p] = cur_v
            matched_value[cur_v] = cur_p
            if cur_p == start:
                break
            assert prev_v is not None
            cur_p = parent_pattern[cur_p]
            cur_v = prev_v
    return True


def json_matches(value: object, pattern: object) -> bool:
    if isinstance(pattern, Mapping):
        return isinstance(value, Mapping) and all(
            key in value and json_matches(value[key], expected) for key, expected in pattern.items()
        )
    if isinstance(pattern, (list, tuple)):
        return isinstance(value, (list, tuple)) and _distinct_list_matches(value, pattern)
    return json_equal(value, pattern)


@dataclass(frozen=True)
class ServiceInstance:
    id: str
    kind: str
    state: JsonObject = field(default_factory=dict)


@dataclass(frozen=True)
class Notice:
    recipients: tuple[str, ...]
    kind: NotificationKind
    ref: str
    summary: str


@dataclass(frozen=True)
class Context:
    now: int
    actor: Actor
    actors: Mapping[str, Actor]
    service_id: str
    chat_id: str | None = None
    task_id: str | None = None
    notices: list[Notice] = field(default_factory=list)
    reserved_ids: frozenset[str] = field(default_factory=frozenset)

    def notify(
        self, recipients: Iterable[str], kind: NotificationKind, ref: str, summary: str
    ) -> None:
        self.notices.append(Notice(tuple(dict.fromkeys(recipients)), kind, ref, summary))


@dataclass(frozen=True)
class Transition[S]:
    new_state: S
    result: JsonValue = field(default_factory=dict)
    emissions: tuple[Event, ...] = ()
    status: ResultStatus = ResultStatus.SUCCEEDED
    error: str | None = None
    notices: tuple[Notice, ...] = ()
    wait_until: int | None = None


class Result(Fact):
    id: str
    status: ResultStatus
    value: FrozenJson
    error: str | None
    time: int
    invocation_id: str
    event_id: str | None = None


class PendingWait(Fact):
    invocation: Invocation
    since: int
    until: int


class TraceEntry(Fact):
    sequence: int
    time: int
    kind: str
    payload: FrozenJson
    actor_id: str | None = None
    invocation_id: str | None = None
    event_id: str | None = None
    task_id: str | None = None
    chat_id: str | None = None
    cause_id: str | None = None
