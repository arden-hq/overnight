import shutil
import signal
import subprocess
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from overnight.adapters.processes import STOP_GRACE_SECONDS, ProcessTree
from overnight.adapters.workbench.models import (
    OperationState,
    RunOperation,
    WorkbenchError,
    iso_timestamp,
    not_found,
)
from overnight.adapters.workbench.run_store import RUN_MARKERS

OUTPUT_TAIL_BYTES = 16 * 1024


class _Tail:
    def __init__(self) -> None:
        self.data = bytearray()

    def feed(self, stream: Any) -> None:
        for chunk in iter(lambda: stream.read1(4096), b""):
            self.data.extend(chunk)
            del self.data[:-OUTPUT_TAIL_BYTES]
        stream.close()

    def text(self) -> str:
        return self.data.decode("utf-8", errors="replace")


@dataclass
class _Operation:
    id: str
    scenario: str
    scenario_id: str | None
    run_id: str
    out: Path
    command: list[str]
    process: subprocess.Popen[bytes]
    started: float
    stdout: _Tail = field(default_factory=_Tail)
    stderr: _Tail = field(default_factory=_Tail)
    ended: float | None = None
    stop_requested: bool = False
    frozen: Path | None = None
    tree: ProcessTree = field(init=False)

    def __post_init__(self) -> None:
        self.tree = ProcessTree(self.process)

    def send(self, sig: signal.Signals) -> None:
        self.tree.send(sig)

    def view(self) -> RunOperation:
        code = self.process.poll()
        if code is None:
            state: OperationState = "running"
        elif (self.out / "verdict.json").is_file():
            state = "finished"
        else:
            state = "stopped" if self.stop_requested else "failed"
        known = (self.out / RUN_MARKERS[0]).is_file()
        return RunOperation(
            id=self.id,
            scenario=self.scenario,
            scenario_id=self.scenario_id,
            run_id=self.run_id if known else None,
            out=str(self.out),
            command=self.command,
            state=state,
            stop_requested=self.stop_requested,
            exit_code=code,
            started=iso_timestamp(self.started),
            ended=iso_timestamp(self.ended) if self.ended is not None else None,
            stdout_tail=self.stdout.text(),
            stderr_tail=self.stderr.text(),
        )


class Operations:
    def __init__(self, stop_grace: float = STOP_GRACE_SECONDS) -> None:
        self._items: OrderedDict[str, _Operation] = OrderedDict()
        self._lock = threading.Lock()
        self.stop_grace = stop_grace

    def active(self) -> _Operation | None:
        last = next(reversed(self._items.values()), None)
        return last if last is not None and last.process.poll() is None else None

    def get(self, operation_id: str) -> _Operation:
        found = self._items.get(operation_id)
        if found is None:
            raise not_found("operation", operation_id)
        return found

    def start(
        self,
        command: list[str],
        *,
        out: Path,
        run_id: str,
        scenario: str,
        scenario_id: str | None,
        frozen: Path | None = None,
    ) -> _Operation:
        with self._lock:
            busy = self.active()
            if busy is not None:
                raise WorkbenchError(
                    409, "busy", "another run is in progress", {"operation": busy.id}
                )
            process = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
            started = time.time()
            operation = _Operation(
                id=f"op-{int(started * 1000):x}",
                scenario=scenario,
                scenario_id=scenario_id,
                run_id=run_id,
                out=out,
                command=command,
                process=process,
                started=started,
                frozen=frozen,
            )
            self._items[operation.id] = operation
            while len(self._items) > 20:
                self._items.popitem(last=False)
        assert process.stdout is not None and process.stderr is not None
        for tail, stream in (
            (operation.stdout, process.stdout),
            (operation.stderr, process.stderr),
        ):
            threading.Thread(target=tail.feed, args=(stream,), daemon=True).start()

        def wait() -> None:
            process.wait()
            if frozen is not None:
                shutil.rmtree(frozen, ignore_errors=True)
            operation.ended = time.time()

        threading.Thread(target=wait, daemon=True).start()
        return operation

    def stop(self, operation_id: str) -> _Operation:
        operation = self.get(operation_id)
        process = operation.process
        if process.poll() is not None:
            return operation
        operation.stop_requested = True
        operation.send(signal.SIGTERM)

        def escalate() -> None:
            try:
                process.wait(self.stop_grace)
            except subprocess.TimeoutExpired:
                pass
            operation.send(signal.SIGKILL)

        threading.Thread(target=escalate, daemon=True).start()
        return operation

    def close(self) -> None:
        running = [item for item in self._items.values() if item.process.poll() is None]
        for operation in running:
            operation.stop_requested = True
            operation.send(signal.SIGTERM)
        deadline = time.monotonic() + self.stop_grace
        for operation in running:
            try:
                operation.process.wait(max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                pass
            operation.send(signal.SIGKILL)


def run_dir_name(scenario_id: str, root: Path) -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    name, suffix = f"{scenario_id}-{stamp}", 1
    while (root / name).exists():
        suffix += 1
        name = f"{scenario_id}-{stamp}-{suffix}"
    return name
