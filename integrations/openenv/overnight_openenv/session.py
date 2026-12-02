import asyncio
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from uuid import uuid4

import uvicorn
from openenv.core.env_server.mcp_types import Tool
from openenv.core.harness import (
    Message,
    ResourceSession,
    ResourceSessionFactory,
    ToolResult,
    TrainingTrace,
    VerifyResult,
)
from openenv.core.harness.capture.contract import to_training_trace
from openenv.core.harness.capture.export import export_session
from openenv.core.harness.capture.server import create_app
from openenv.core.harness.capture.sessions import Session, Upstream, extract_api_key
from openenv.core.harness.capture.upstream import training_sampling
from overnight_rollout_client import (
    build_worker_command,
    host_bind_address,
    interrupt_then_kill_group_sync,
    normalize_families,
    parse_rollout_result,
)

from overnight_openenv.cases import Case, family_cases, overnight_python

POLICY_KEY = "OVERNIGHT_POLICY_KEY"
OPENROUTER_PRESET_KEY_VARIABLE = "OPENROUTER_API_KEY"
EPISODE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")


class OvernightError(RuntimeError):
    """The episode says nothing about the policy: Overnight could not run or grade it, or the
    engine failed under it. TRL scores the rollout as unscorable and drops it."""


@dataclass
class _CallState:
    disconnected: asyncio.Event = field(default_factory=asyncio.Event)
    watcher: asyncio.Task[None] | None = None
    answered: bool = False
    status: int | None = None


class UnansweredCallsByKey:
    def __init__(self, app: Any) -> None:
        self.app = app
        self.open: Counter[str] = Counter()
        self.abandoned: Counter[str] = Counter()
        self.proxy_refused: Counter[str] = Counter()
        self.lock = threading.Lock()

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {
            name.decode("latin-1"): value.decode("latin-1") for name, value in scope["headers"]
        }
        key = extract_api_key(headers) or ""
        state = _CallState()

        async def watch() -> None:
            # After the body, the server's next message is the client's disconnect.
            message = await receive()
            if message["type"] == "http.disconnect":
                state.disconnected.set()

        async def receiving() -> Any:
            if state.watcher is not None:
                await state.disconnected.wait()
                return {"type": "http.disconnect"}
            message = await receive()
            if message["type"] == "http.request" and not message.get("more_body"):
                state.watcher = asyncio.ensure_future(watch())
            return message

        async def sending(message: Any) -> None:
            if message["type"] == "http.response.start":
                state.status = int(message.get("status", 0))
            if message["type"] == "http.response.body" and not message.get("more_body"):
                state.answered = not state.disconnected.is_set()
            await send(message)

        with self.lock:
            self.open[key] += 1
        try:
            await self.app(scope, receiving, sending)
        finally:
            if state.watcher is not None and not state.watcher.done():
                state.watcher.cancel()
            self._finish_call(key, state.disconnected.is_set(), state.answered, state.status)

    def _finish_call(
        self,
        key: str,
        disconnected: bool,
        answered: bool,
        status: int | None,
    ) -> None:
        with self.lock:
            self.open[key] -= 1
            if disconnected and not answered:
                self.abandoned[key] += 1
            elif status is not None and status >= 400:
                self.proxy_refused[key] += 1

    def unanswered(self, key: str) -> int:
        with self.lock:
            return max(0, self.open[key]) + self.abandoned[key]

    def refused(self, key: str) -> int:
        with self.lock:
            return self.proxy_refused[key]

    def forget(self, key: str) -> None:
        with self.lock:
            self.abandoned.pop(key, None)
            self.proxy_refused.pop(key, None)
            if self.open[key] <= 0:
                del self.open[key]


class CaptureProxy:
    """OpenEnv's capture proxy on a loopback port of this process. Its session routes are closed
    by a random admin key; this process reads the registry directly."""

    def __init__(self, *, max_output_tokens: int | None, bind_host: str = "127.0.0.1") -> None:
        self.app = create_app(admin_key=secrets.token_hex(16), max_output_tokens=max_output_tokens)
        self.unanswered_calls = UnansweredCallsByKey(self.app)
        self.bind_host = bind_host
        listener = socket.socket()
        listener.bind((bind_host, 0))
        self.port: int = listener.getsockname()[1]
        self._server = uvicorn.Server(uvicorn.Config(self.unanswered_calls, log_level="warning"))
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread = threading.Thread(target=self._run_server, args=(listener,), daemon=True)
        self._thread.start()
        deadline = time.monotonic() + 30
        while not self._server.started or self._loop is None:
            if not self._thread.is_alive() or time.monotonic() > deadline:
                raise RuntimeError("OpenEnv's capture proxy did not start")
            time.sleep(0.05)

    def _run_server(self, listener: socket.socket) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._server.serve(sockets=[listener]))
        finally:
            loop.close()

    @property
    def base_url(self) -> str:
        return f"http://{self.bind_host}:{self.port}/v1"

    def open(self, upstream: Upstream, **options: Any) -> Session:
        assert self._loop is not None
        client, level = asyncio.run_coroutine_threadsafe(
            self.app.state.upstreams.resolve(upstream), self._loop
        ).result(timeout=30)
        upstream = replace(upstream, model=client.served_model or upstream.model)
        return self.app.state.registry.create(upstream=upstream, capture_level=level, **options)

    def close(self, session: Session) -> None:
        self.app.state.registry.delete(session.session_id)
        self.unanswered_calls.forget(session.session_id)

    def stop(self) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=10)


def operator_key_variable(operator_model: dict[str, Any]) -> str:
    provider = operator_model.get("provider", "openrouter")
    if provider == "openrouter":
        return OPENROUTER_PRESET_KEY_VARIABLE
    if isinstance(provider, dict) and isinstance(provider.get("api_key_env"), str):
        return provider["api_key_env"]
    raise ValueError("operator_model.provider must be 'openrouter' or name its api_key_env")


class OvernightSession(ResourceSession):
    """One Overnight episode. `wait_for_completion` runs it; `fetch_training_trace` returns the
    policy calls the proxy captured; `verify` returns Overnight's reward."""

    def __init__(
        self,
        *,
        case: Case,
        proxy: CaptureProxy,
        capture: Session,
        request: dict[str, Any],
        environ: dict[str, str],
        command: list[str],
        timeout_s: float,
    ) -> None:
        self.case = case
        self._proxy = proxy
        self._capture = capture
        self._request = request
        self._environ = environ
        self._command = command
        self._timeout_s = timeout_s
        self._process: subprocess.Popen[bytes] | None = None
        self._lock = threading.Lock()
        self._closed = False
        self.reward: float | None = None
        self.result: dict[str, Any] = {}

    def initial_messages(self) -> list[Message]:
        return _case_id_as_prompt(self.case.id)

    def list_tools(self) -> list[Tool]:
        return []

    def call_tool(self, name: str, arguments: dict[str, Any]) -> ToolResult:
        return ToolResult(error="the agent owns its loop inside Overnight's episode")

    def verify(self, transcript: list[Message], final_state: Any | None = None) -> VerifyResult:
        return VerifyResult(
            env_reward=self.reward,
            done=self.reward is not None,
            metrics={"overnight_passed": float(self.result.get("verdict") == "passed")},
            artifacts={"overnight": self.result},
        )

    def close(self) -> None:
        with self._lock:
            self._closed = True
            process = self._process
        if process is not None:
            interrupt_then_kill_group_sync(process)
        self._proxy.close(self._capture)

    def wait_for_completion(self, timeout_s: float | None = None) -> int:
        effective_timeout = self._timeout_s if timeout_s is None else timeout_s
        result = self._run_worker(effective_timeout)
        if self._capture.upstream_errors:
            raise OvernightError(
                f"{self._capture.upstream_errors} policy call(s) failed at the engine"
            )
        refused = self._proxy.unanswered_calls.refused(self._capture.session_id)
        if refused:
            raise OvernightError(f"{refused} policy call(s) were refused by the capture proxy")
        if result is None:
            if not self._capture.graph.stats()["n_turns"]:
                raise OvernightError(
                    f"the deadline ({effective_timeout}s) passed before any policy call completed"
                )
            self.result = {"episode": self._request["id"], "timed_out": True}
            self.reward = 0.0
            if self._untrainable_reason() is None:
                raise TimeoutError(f"the agent ran past {effective_timeout} seconds")
            return 1
        outcome = parse_rollout_result(result, OvernightError)
        self.result = {
            "episode": result["id"],
            "scenario_id": result["scenario_id"],
            "verdict": result["verdict"],
            "disposition": outcome.disposition,
            "score": result["score"],
            "reward": outcome.reward,
            "failure": result["failure"],
            "policy_model": result["policy_model"],
            "usage": result["usage"],
            "operator_usage": result["operator_usage"],
        }
        if outcome.agent_failure:
            self.reward = 0.0
            return 1
        if not self._capture.graph.stats()["n_turns"]:
            raise OvernightError("the episode was graded but no policy call reached the proxy")
        problem = self._untrainable_reason()
        if problem is not None:
            raise OvernightError(f"the capture cannot be trained on: {problem}")
        self.reward = outcome.reward
        return 0

    def _untrainable_reason(self) -> str | None:
        try:
            self.fetch_training_trace()
        except (ValueError, TypeError, KeyError) as error:
            return str(error) or type(error).__name__
        return None

    def fetch_training_trace(self) -> TrainingTrace:
        document = export_session(
            self._capture, include_messages=True, capture_level=self._capture.capture_level
        )
        return to_training_trace(self._capture.graph, document)

    def _run_worker(self, timeout_s: float) -> dict[str, Any] | None:
        with self._lock:
            if self._closed:
                raise OvernightError("the session was closed before it ran")
            process = self._process = subprocess.Popen(
                self._command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=self._environ,
                start_new_session=True,
            )
        line = json.dumps(self._request).encode() + b"\n"
        try:
            stdout, stderr = process.communicate(line, timeout=timeout_s)
        except subprocess.TimeoutExpired:
            unanswered = self._proxy.unanswered_calls.unanswered(self._capture.session_id)
            interrupt_then_kill_group_sync(process, drain_pipes=True)
            if unanswered:
                raise OvernightError(
                    f"the deadline passed with {unanswered} policy call(s) at the engine"
                ) from None
            return None
        except BaseException:
            interrupt_then_kill_group_sync(process, drain_pipes=True)
            raise
        unanswered = self._proxy.unanswered_calls.unanswered(self._capture.session_id)
        if unanswered:
            raise OvernightError(f"the episode ended with {unanswered} policy call(s) unanswered")
        response = stdout.strip().rsplit(b"\n", 1)[-1]
        if process.returncode != 0 or not response:
            detail = stderr.decode().strip()[-2000:] or "<no output>"
            raise OvernightError(
                f"Overnight's rollout worker exited {process.returncode}: {detail}"
            )
        return json.loads(response)


class OvernightSessionFactory(ResourceSessionFactory[OvernightSession]):
    """Sessions over the cases of one or more generated families, for `HarnessAsyncGRPOTrainer`."""

    def __init__(
        self,
        family: str | Path | Sequence[str | Path],
        *,
        llm_url: str,
        model: str,
        agent: str | Path | dict[str, Any],
        operator_model: dict[str, Any],
        held_out: list[str | Path] | None = None,
        python: str | None = None,
        sampling: dict[str, Any] | None = None,
        engine_api_key_env: str | None = None,
        agent_timeout_s: float = 1800.0,
        max_model_calls: int = 0,
        max_output_tokens: int | None = 8192,
        pass_env: tuple[str, ...] = (),
        root: str | Path | None = None,
        keep: bool = False,
    ) -> None:
        if not operator_model or "model" not in operator_model:
            raise ValueError(
                "operator_model must name a fixed operator model: unset, a persona case would "
                "have no operator, and the policy under training must not answer as one"
            )
        self.operator_key_env = operator_key_variable(operator_model)
        if self.operator_key_env not in os.environ:
            raise ValueError(f"set {self.operator_key_env}, the operator model's key")
        if isinstance(agent, (str, Path)):
            agent = json.loads(Path(agent).read_text(encoding="utf-8"))
        text = json.dumps(agent)
        if "{policy.base_url}" not in text or "{policy.api_key_env}" not in text:
            raise ValueError(
                "the agent must name {policy.base_url} and {policy.api_key_env}, so its calls "
                "reach the capture proxy under its session key"
            )
        self.families = normalize_families(family)
        self.family = self.families[0]
        self.held_out = [Path(folder) for folder in held_out or []]
        self.python = python or overnight_python()
        self.llm_url = llm_url
        self.model = model
        self.agent = agent
        self.operator_model = operator_model
        self.sampling = training_sampling(sampling) if sampling is not None else None
        self.engine_api_key_env = engine_api_key_env
        self.agent_timeout_s = agent_timeout_s
        self.max_model_calls = max_model_calls
        self.max_output_tokens = max_output_tokens
        self.pass_env = tuple(pass_env)
        self._owns_root = root is None
        self.root = Path(root) if root is not None else None
        self.keep = keep
        self._cases: dict[str, Case] | None = None
        self._proxy: CaptureProxy | None = None
        self._lock = threading.Lock()

    def __getstate__(self) -> dict[str, Any]:
        state = dict(self.__dict__)
        state.update(_proxy=None, _lock=None)
        return state

    def __setstate__(self, state: dict[str, Any]) -> None:
        self.__dict__.update(state, _lock=threading.Lock())

    def cases(self) -> dict[str, Case]:
        with self._lock:
            if self._cases is None:
                self._cases = family_cases(self.python, self.families, self.held_out)
            return self._cases

    def prompt_rows(self) -> list[dict[str, Any]]:
        """Dataset rows for TRL: the case id as the prompt, which `create` reads back. The agent
        never sees it."""
        return [
            {"prompt": _case_id_as_prompt(case_id), "case_id": case_id} for case_id in self.cases()
        ]

    def proxy(self) -> CaptureProxy:
        with self._lock:
            if self._proxy is None:
                self._proxy = CaptureProxy(
                    max_output_tokens=self.max_output_tokens,
                    bind_host=host_bind_address(
                        contained=isinstance(self.agent, dict) and "container" in self.agent
                    ),
                )
                if self.root is None:
                    self.root = Path(tempfile.mkdtemp(prefix="overnight-openenv-"))
            return self._proxy

    def close(self) -> None:
        with self._lock:
            proxy, self._proxy = self._proxy, None
            root = self.root if self._owns_root and not self.keep else None
            if root is not None:
                self.root = None
        if proxy is not None:
            proxy.stop()
        if root is not None:
            shutil.rmtree(root, ignore_errors=True)

    def create(
        self, task: Any, seed: int | None = None, episode_id: str | None = None
    ) -> OvernightSession:
        case = self.cases()[_case_id_from_prompt(task)]
        proxy = self.proxy()
        assert self.root is not None
        engine_key = os.environ.get(self.engine_api_key_env) if self.engine_api_key_env else None
        capture = proxy.open(
            Upstream(llm_url=self.llm_url, model=self.model, api_key=engine_key),
            purpose="train",
            sampling=self.sampling,
            max_model_calls=self.max_model_calls,
            case=case.id,
        )
        episode = episode_id if episode_id and EPISODE_ID.fullmatch(episode_id) else uuid4().hex
        request: dict[str, Any] = {
            "id": episode,
            "scenario": case.scenario,
            "agent": self.agent,
            "policy": {
                "provider": {"base_url": proxy.base_url, "api_key_env": POLICY_KEY},
                "model": self.model,
            },
            "capture": False,
        }
        if case.has_persona:
            request["operator_model"] = self.operator_model
            # On the worker's input, never in its environment, which a host agent can read.
            request["operator_key"] = os.environ[self.operator_key_env]
        command = build_worker_command(
            self.python,
            self.root,
            pass_env=(POLICY_KEY, *self.pass_env),
            keep=self.keep,
        )
        return OvernightSession(
            case=case,
            proxy=proxy,
            capture=capture,
            request=request,
            environ=os.environ | {POLICY_KEY: capture.session_id},
            command=command,
            timeout_s=self.agent_timeout_s,
        )


def _case_id_as_prompt(case_id: str) -> list[Message]:
    return [{"role": "user", "content": case_id}]


def _case_id_from_prompt(task: Any) -> str:
    if isinstance(task, list) and task and isinstance(task[-1], dict):
        return str(task[-1].get("content") or "")
    if isinstance(task, dict):
        return str(task.get("case_id") or task.get("content") or "")
    return str(task)
