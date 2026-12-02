import asyncio
import atexit
import contextlib
import json
import os
import shutil
import tempfile
from collections.abc import Generator
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import verifiers.v1 as vf
from overnight_rollout_client import (
    build_worker_command,
    has_persona,
    host_bind_address,
    interrupt_then_kill_group_async,
    overnight_python,
    parse_rollout_result,
)
from pydantic import Field

from overnight_verifiers.forwarder import PolicyForwarder
from overnight_verifiers.taskset import (
    SETUP_TIMEOUT_FLAG,
    UNANSWERED_WHEN_CANCELLED,
    OvernightError,
    engine_fault,
)

POLICY_KEY = "OVERNIGHT_POLICY_KEY"
OPERATOR_KEY = "OVERNIGHT_OPERATOR_KEY"


@dataclass(frozen=True)
class Connection:
    endpoint: str
    secret: str
    model: str


_SESSIONS_BY_ROLE: ContextVar[dict[str, Connection]] = ContextVar("overnight_episode_sessions")


@contextlib.contextmanager
def own_episode_sessions() -> Generator[None, None, None]:
    token = _SESSIONS_BY_ROLE.set({})
    try:
        yield
    finally:
        _SESSIONS_BY_ROLE.reset(token)


class OvernightHarnessConfig(vf.HarnessConfig):
    python: str = Field(default_factory=overnight_python)
    """Overnight's interpreter. Default: `OVERNIGHT_PYTHON`."""
    agent: Path | None = None
    """An Overnight agent document (JSON) that names the policy with `{policy.base_url}`,
    `{policy.api_key_env}` and `{policy.model}`. None keeps each case's own agent and uses no
    policy, which only smoke-tests the wiring."""
    root: Path | None = None
    """Folder for episode folders, one per rollout. Default: a new temporary folder."""
    keep: bool = False
    """Keep each episode's folder under `root`."""
    operator_model: dict[str, Any] = Field(default_factory=dict)
    """Bounds for Overnight's operator model (`max_calls`, `max_cost_usd`, ...). The operator's
    endpoint and model always come from the env's `operator` session."""


class OvernightHarness(vf.Harness[OvernightHarnessConfig]):
    """Runs one Overnight episode per rollout through `overnight.adapters.rollout`. The worker
    is a host process: Overnight decides whether the agent runs in a container."""

    NEEDS_CONTAINER = False

    def __init__(self, config: OvernightHarnessConfig) -> None:
        super().__init__(config)
        self._agent: dict[str, Any] | None = (
            json.loads(config.agent.read_text(encoding="utf-8"))
            if config.agent is not None
            else None
        )
        self._owns_root = config.root is None
        self._root = config.root or Path(tempfile.mkdtemp(prefix="overnight-verifiers-"))
        if self._owns_root and not config.keep:
            atexit.register(shutil.rmtree, self._root, True)

    async def session(self, ctx, trace, runtime, endpoint, secret, mcp_urls, data, **kwargs):
        sessions = _SESSIONS_BY_ROLE.get(None)
        if sessions is not None and trace.agent is not None and trace.agent.name:
            sessions[trace.agent.name] = Connection(endpoint, secret, ctx.model)
        return await super().session(
            ctx, trace, runtime, endpoint, secret, mcp_urls, data, **kwargs
        )

    def _request(
        self,
        episode: str,
        scenario: dict[str, Any],
        policy: Connection,
        operator: Connection | None,
    ) -> dict[str, Any]:
        request: dict[str, Any] = {"id": episode, "scenario": scenario, "capture": False}
        if self._agent is not None:
            request["agent"] = self._agent
            request["policy"] = {
                "provider": {"base_url": policy.endpoint, "api_key_env": POLICY_KEY},
                "model": policy.model,
            }
        if has_persona(scenario):
            if operator is None:
                raise OvernightError("a persona case needs the env's operator session")
            op_defaults: dict[str, Any] = {
                "input_usd_per_million": 0.0,
                "output_usd_per_million": 0.0,
                "max_cost_usd": 0.0,
            }
            if (
                "input_usd_per_million" in self.config.operator_model
                or "output_usd_per_million" in self.config.operator_model
                or "max_cost_usd" in self.config.operator_model
            ):
                op_defaults = {}
            request["operator_model"] = {
                **op_defaults,
                **self.config.operator_model,
                "provider": {"base_url": operator.endpoint, "api_key_env": OPERATOR_KEY},
                "model": operator.model,
            }
            # On the worker's stdin, never in its environment: a host agent can read the
            # environment its ancestors started with (`ps eww`), but not their input.
            request["operator_key"] = operator.secret
        return request

    async def launch(
        self, ctx, trace, runtime, endpoint, secret, mcp_urls, data
    ) -> vf.ProgramResult:
        if not self.config.python:
            raise OvernightError(
                "set OVERNIGHT_PYTHON or harness.python to Overnight's interpreter"
            )
        operator = _SESSIONS_BY_ROLE.get({}).get("operator")
        bind_host = host_bind_address(
            contained=isinstance(self._agent, dict) and "container" in self._agent
        )
        forwarder = PolicyForwarder(endpoint, bind_host=bind_host)
        async with forwarder.serving() as forwarded:
            policy = Connection(forwarded, secret, ctx.model)
            request = self._request(trace.id, data.scenario, policy, operator)
            environ = os.environ | self.config.resolved_env | {POLICY_KEY: secret}
            kept_in_clean_env = [POLICY_KEY, *self.config.resolved_env]
            result = await self._run_worker(
                json.dumps(request), environ, kept_in_clean_env, trace, forwarder
            )
            unanswered = forwarder.unanswered
        if unanswered:
            raise OvernightError(
                f"the episode ended with {unanswered} policy call(s) the harness got no answer to"
            )
        outcome = parse_rollout_result(result, OvernightError)
        fault = engine_fault(trace)
        if fault is not None:
            raise OvernightError(f"the model engine failed under the policy: {fault}")
        trace.info["overnight"] = {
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
        return vf.ProgramResult(exit_code=0, stdout="", stderr="")

    async def _run_worker(
        self,
        line: str,
        environ: dict[str, str],
        kept_in_clean_env: list[str],
        trace: vf.Trace,
        forwarder: PolicyForwarder,
    ) -> dict[str, Any]:
        command = build_worker_command(
            self.config.python,
            self._root,
            pass_env=kept_in_clean_env,
            keep=self.config.keep,
        )
        process: asyncio.subprocess.Process | None = None
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=environ,
                start_new_session=True,
            )
            stdout, stderr = await process.communicate(line.encode() + b"\n")
        except BaseException:
            if process is None:
                trace.info[SETUP_TIMEOUT_FLAG] = True
            else:
                trace.info[UNANSWERED_WHEN_CANCELLED] = forwarder.unanswered
                await asyncio.shield(interrupt_then_kill_group_async(process))
            raise
        response = stdout.strip().rsplit(b"\n", 1)[-1]
        if process.returncode != 0 or not response:
            detail = stderr.decode().strip()[-2000:] or "<no output>"
            raise OvernightError(
                f"Overnight's rollout worker exited {process.returncode}: {detail}"
            )
        return json.loads(response)
