import asyncio
import json
import re
import shutil
import sys
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel, JsonValue, ValidationError
from pydantic.json_schema import models_json_schema
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from overnight.adapters.workbench.models import (
    RESPONSE_MODELS,
    ApiError,
    FamilyList,
    FamilySummary,
    RunRef,
    ScenarioDetail,
    ScenarioList,
    StatusResponse,
    WorkbenchConfig,
    WorkbenchError,
    as_obj,
    as_str,
    encode_id,
    not_found,
    read_bytes,
    valid_id,
)
from overnight.adapters.workbench.operations import Operations, run_dir_name
from overnight.adapters.workbench.run_store import RunStore, SuiteStore
from overnight.adapters.workbench.scenario_store import (
    SAVE_LOCK,
    ScenarioEntry,
    ScenarioLocation,
    ScenarioStore,
    check_scenario,
    discover_scenarios,
    live_refusal,
    scenario_summary,
)
from overnight.domain.contracts import ScenarioError
from overnight.execution.inspection import TraceQuery, query_trace
from overnight.execution.qa import check_scenario as run_scenario_qa
from overnight.execution.run_view import scenario_checks, service_views
from overnight.families import FAMILIES
from overnight.services.catalog import BUILTIN_SERVICES

MAX_BODY_BYTES = 8 * 1024 * 1024
LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_MUTATING = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _max_body_bytes() -> int:
    package = sys.modules.get("overnight.adapters.workbench")
    limit = (
        getattr(package, "MAX_BODY_BYTES", MAX_BODY_BYTES)
        if package is not None
        else MAX_BODY_BYTES
    )
    return limit if isinstance(limit, int) else MAX_BODY_BYTES


def _json(model: BaseModel, status: int = 200) -> Response:
    return Response(model.model_dump_json(), status_code=status, media_type="application/json")


def _int_param(request: Request, name: str) -> int | None:
    value = request.query_params.get(name)
    if value is None:
        return None
    try:
        return int(value)
    except ValueError as error:
        raise WorkbenchError(400, "bad_request", f"{name} must be an integer") from error


def _trace_query(request: Request) -> TraceQuery:
    params = request.query_params
    try:
        return TraceQuery(
            kind=params.get("kind"),
            task_id=params.get("task"),
            chat_id=params.get("chat"),
            actor_id=params.get("actor"),
            invocation_id=params.get("invocation"),
            event_id=params.get("event"),
            time_from=_int_param(request, "from"),
            time_to=_int_param(request, "to"),
            limit=_int_param(request, "limit"),
        )
    except ValidationError as error:
        detail = error.errors(include_url=False)[0]
        raise WorkbenchError(400, "bad_request", str(detail["msg"])) from error


def _reject_duplicates(pairs: list[tuple[str, JsonValue]]) -> dict[str, JsonValue]:
    result: dict[str, JsonValue] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


async def _body(request: Request) -> dict[str, JsonValue]:
    limit = _max_body_bytes()
    too_large = WorkbenchError(413, "too_large", "request body is too large")
    declared = request.headers.get("content-length")
    if declared is not None:
        if not declared.strip().isdigit():
            raise WorkbenchError(400, "bad_request", "Content-Length must be an integer")
        if int(declared) > limit:
            raise too_large
    received = bytearray()
    async for chunk in request.stream():
        received.extend(chunk)
        if len(received) > limit:
            raise too_large
    raw = bytes(received)
    try:
        body = json.loads(raw, object_pairs_hook=_reject_duplicates)
    except ValueError as error:
        raise WorkbenchError(400, "bad_request", f"request body is not JSON: {error}") from error
    if not isinstance(body, dict):
        raise WorkbenchError(400, "bad_request", "request body must be a JSON object")
    return body


def _document(body: dict[str, JsonValue]) -> dict[str, JsonValue]:
    document = body.get("scenario")
    if not isinstance(document, dict):
        raise WorkbenchError(422, "invalid_scenario", "scenario must be a JSON object")
    return document


def _if_match(request: Request) -> str:
    value = request.headers.get("if-match")
    if not value:
        raise WorkbenchError(428, "etag_required", "If-Match with the scenario ETag is required")
    return value.removeprefix("W/").strip().strip('"')


class WorkbenchApi:
    def __init__(self, config: WorkbenchConfig) -> None:
        self.config = config
        self.runs = RunStore(config.runs_roots)
        self.suites = SuiteStore(config.runs_roots)
        self.scenarios = ScenarioStore(config.scenarios_roots)
        self.operations = Operations()

    def _last_runs(self) -> dict[str, RunRef]:
        latest: dict[str, RunRef] = {}
        for run in self.runs.list_runs().runs:
            if run.has_variation or run.has_overrides:
                continue
            if run.scenario_id is not None and run.scenario_id not in latest:
                latest[run.scenario_id] = RunRef(
                    id=run.id, verdict=run.verdict, modified=run.modified
                )
        return latest

    async def status(self, _: Request) -> Response:
        config = self.config
        return _json(
            StatusResponse(
                service="overnight-workbench",
                version=config.version,
                runs_roots=[str(path) for path in config.runs_roots],
                scenarios_roots=[str(path) for path in config.scenarios_roots],
                allow_live=config.allow_live,
                operation=active.view() if (active := self.operations.active()) else None,
            )
        )

    async def list_scenarios(self, _: Request) -> Response:
        latest = self._last_runs()
        return _json(
            ScenarioList(
                scenarios=[
                    scenario_summary(
                        location, entry, latest.get(entry.scenario_id or ""), self.config
                    )
                    for location, entry in self.scenarios.scenarios()
                ]
            )
        )

    def _scenario_detail(self, location: ScenarioLocation, entry: ScenarioEntry) -> Response:
        latest = self._last_runs().get(entry.scenario_id or "")
        response = _json(
            ScenarioDetail(
                summary=scenario_summary(location, entry, latest, self.config),
                scenario=entry.document,
                services=service_views(entry.document, BUILTIN_SERVICES),
                checks=scenario_checks(entry.document),
            )
        )
        response.headers["ETag"] = f'"{entry.etag}"'
        return response

    async def get_scenario(self, request: Request) -> Response:
        return self._scenario_detail(*self.scenarios.find(request.path_params["scenario_id"]))

    async def validate_scenario(self, request: Request) -> Response:
        self.scenarios.find(request.path_params["scenario_id"])
        return _json(check_scenario(_document(await _body(request))))

    async def qa_scenario(self, request: Request) -> Response:
        location, entry = self.scenarios.find(request.path_params["scenario_id"])
        body = await _body(request)
        raw_doc = body.get("scenario", entry.document)
        if not isinstance(raw_doc, dict):
            raise WorkbenchError(422, "invalid_scenario", "scenario must be a JSON object")
        validation = check_scenario(raw_doc)
        try:
            qa = await asyncio.to_thread(
                run_scenario_qa,
                validation.scenario_id or location.id,
                raw_doc,
                allow_command=False,
            )
        except (ScenarioError, ValueError) as error:
            raise WorkbenchError(422, "invalid_scenario", str(error)) from error
        return _json(qa)

    async def save_scenario(self, request: Request) -> Response:
        key = request.path_params["scenario_id"]
        etag = _if_match(request)
        document = _document(await _body(request))
        return self._scenario_detail(*self.scenarios.save(key, document, etag))

    def _input_file(self, body: dict[str, JsonValue], name: str) -> Path | None:
        key = body.get(name)
        if key is None:
            return None
        if not isinstance(key, str) or not valid_id(key):
            raise WorkbenchError(400, "bad_request", f"{name} must be a scenario-root file key")
        location = discover_scenarios(self.config.scenarios_roots).get(key)
        if location is None:
            raise not_found(name, key)
        return location.path

    async def start_run(self, request: Request) -> Response:
        body = await _body(request)
        key = body.get("scenario")
        if not isinstance(key, str):
            raise WorkbenchError(400, "bad_request", "scenario must be a scenario key")
        location, _ = self.scenarios.find(key)
        overrides = self._input_file(body, "overrides")
        variation = self._input_file(body, "variation")
        if not self.config.runs_roots:
            raise WorkbenchError(409, "no_runs_root", "the server has no runs root to write to")
        with SAVE_LOCK:
            try:
                raw = read_bytes(location.path)
                document = json.loads(raw)
            except (OSError, ValueError) as error:
                raise WorkbenchError(
                    422, "invalid_scenario", "scenario file is unreadable"
                ) from error
            kind = as_str(as_obj(as_obj(document).get("agent")).get("kind"))
            refusal = live_refusal(document, allow_live=self.config.allow_live)
            if refusal is not None:
                raise WorkbenchError(
                    403,
                    "live_refused",
                    refusal,
                    {"scenario": key, "agent_kind": kind},
                )
            scenario_id = check_scenario(document).scenario_id
            root = Path(self.config.runs_roots[0]).absolute()
            root.mkdir(parents=True, exist_ok=True)
            name = run_dir_name(re.sub(r"[^A-Za-z0-9._-]", "-", scenario_id), root)
            out = root / name
            frozen = Path(tempfile.mkdtemp(prefix="overnight-workbench-"))
            scenario_copy = frozen / location.path.name
            scenario_copy.write_bytes(raw)
            command = [str(Path(sys.prefix) / "bin" / "overnight"), "run", str(scenario_copy)]
            for flag, path in (("--overrides", overrides), ("--variation", variation)):
                if path is not None:
                    command += [flag, str(path.absolute())]
            command += ["--out", str(out)]
            try:
                operation = self.operations.start(
                    command,
                    out=out,
                    run_id=encode_id(0, (name,)),
                    scenario=location.id,
                    scenario_id=scenario_id,
                    frozen=frozen,
                )
            except BaseException:
                shutil.rmtree(frozen, ignore_errors=True)
                raise
        return _json(operation.view(), 202)

    async def get_operation(self, request: Request) -> Response:
        return _json(self.operations.get(request.path_params["operation_id"]).view())

    async def stop_operation(self, request: Request) -> Response:
        return _json(self.operations.stop(request.path_params["operation_id"]).view())

    async def compare(self, request: Request) -> Response:
        a, b = request.query_params.get("a"), request.query_params.get("b")
        if not a or not b:
            raise WorkbenchError(400, "bad_request", "compare needs run ids a and b")
        return _json(self.runs.compare(a, b))

    async def list_runs(self, request: Request) -> Response:
        return _json(self.runs.list_runs(request.query_params.get("scenario")))

    async def get_run(self, request: Request) -> Response:
        return _json(self.runs.detail(request.path_params["run_id"]))

    async def get_trace(self, request: Request) -> Response:
        query = _trace_query(request)
        return _json(query_trace(self.runs.records(request.path_params["run_id"]), query))

    async def get_entry(self, request: Request) -> Response:
        params = request.path_params
        return _json(self.runs.entry(params["run_id"], params["line"]))

    async def get_artifact(self, request: Request) -> Response:
        name = request.path_params["name"]
        body = self.runs.artifact_bytes(request.path_params["run_id"], name)
        media = "application/x-ndjson" if name.endswith(".jsonl") else "application/json"
        return Response(body, media_type=media)

    async def list_evidence(self, request: Request) -> Response:
        return _json(self.runs.evidence_list(request.path_params["run_id"]))

    async def get_evidence(self, request: Request) -> Response:
        params = request.path_params
        return _json(self.runs.evidence_content(params["run_id"], params["name"]))

    async def list_suites(self, _: Request) -> Response:
        return _json(self.suites.list_suites())

    async def get_suite(self, request: Request) -> Response:
        return _json(self.suites.detail(request.path_params["suite_id"]))

    async def list_families(self, _: Request) -> Response:
        return _json(FamilyList(families=[FamilySummary(id=name) for name in sorted(FAMILIES)]))

    def routes(self) -> list[Route]:
        return [
            Route("/api/status", self.status),
            Route("/api/scenarios", self.list_scenarios),
            Route("/api/scenarios/{scenario_id}", self.get_scenario, methods=["GET"]),
            Route("/api/scenarios/{scenario_id}", self.save_scenario, methods=["PUT"]),
            Route(
                "/api/scenarios/{scenario_id}/validate", self.validate_scenario, methods=["POST"]
            ),
            Route("/api/scenarios/{scenario_id}/qa", self.qa_scenario, methods=["POST"]),
            Route("/api/families", self.list_families, methods=["GET"]),
            Route("/api/suites", self.list_suites, methods=["GET"]),
            Route("/api/suites/{suite_id}", self.get_suite, methods=["GET"]),
            Route("/api/runs", self.list_runs, methods=["GET"]),
            Route("/api/runs", self.start_run, methods=["POST"]),
            Route("/api/operations/{operation_id}", self.get_operation),
            Route("/api/operations/{operation_id}/stop", self.stop_operation, methods=["POST"]),
            Route("/api/compare", self.compare),
            Route("/api/runs/{run_id}", self.get_run),
            Route("/api/runs/{run_id}/trace", self.get_trace),
            Route("/api/runs/{run_id}/entries/{line:int}", self.get_entry),
            Route("/api/runs/{run_id}/artifacts/{name}", self.get_artifact),
            Route("/api/runs/{run_id}/evidence", self.list_evidence, methods=["GET"]),
            Route("/api/runs/{run_id}/evidence/{name:path}", self.get_evidence, methods=["GET"]),
        ]


async def _workbench_error(_: Request, error: Exception) -> Response:
    assert isinstance(error, WorkbenchError)
    return _json(error.error, error.status)


async def _http_error(_: Request, error: Exception) -> Response:
    assert isinstance(error, HTTPException)
    code = "not_found" if error.status_code == 404 else "http_error"
    return _json(ApiError(code=code, message=str(error.detail)), error.status_code)


def _hostname(value: str) -> str:
    try:
        return (urlsplit(value if "://" in value else f"//{value}").hostname or "").lower()
    except ValueError:
        return ""


class _LocalOnly:
    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            request = Request(scope)
            problem = None
            if _hostname(request.headers.get("host", "")) not in LOCAL_HOSTS:
                problem = "requests must address 127.0.0.1 or localhost"
            elif request.method in _MUTATING:
                origin = request.headers.get("origin")
                content = request.headers.get("content-type", "").split(";")[0].strip()
                if origin is not None and _hostname(origin) not in LOCAL_HOSTS:
                    problem = "cross-origin writes are refused"
                elif content != "application/json":
                    problem = "writes must send Content-Type: application/json"
            if problem is not None:
                await _json(ApiError(code="forbidden", message=problem), 403)(scope, receive, send)
                return
        await self.app(scope, receive, send)


def create_app(config: WorkbenchConfig) -> Starlette:
    handlers: Mapping[Any, Callable[..., Any]] = {
        WorkbenchError: _workbench_error,
        HTTPException: _http_error,
    }
    api = WorkbenchApi(config)
    app = Starlette(
        routes=api.routes(),
        exception_handlers=dict(handlers),
        middleware=[Middleware(_LocalOnly)],
    )
    app.state.workbench = api
    return app


def response_schema() -> JsonValue:
    _, schema = models_json_schema(
        [(model, "serialization") for model in RESPONSE_MODELS],
        title="OvernightWorkbenchApi",
        ref_template="#/$defs/{model}",
    )
    schema["type"] = "object"
    schema["properties"] = {
        model.__name__: {"$ref": f"#/$defs/{model.__name__}"} for model in RESPONSE_MODELS
    }
    return schema
