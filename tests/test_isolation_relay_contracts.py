import os
from pathlib import Path
from types import SimpleNamespace

import anyio
import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from overnight.adapters.evidence import UsageMeter
from overnight.adapters.http import serve_http
from overnight.adapters.provider import CompatibleProvider
from overnight.adapters.provider_relay import ProviderRelay, RequestBudget, _captured_call
from overnight.domain.contracts import AgentContainer, ContainerMount
from overnight.execution.container import (
    CAPTURE_DIRECTORY,
    ContainerUnavailable,
    check_mounts,
    host_bind_address,
    keep_agent_folder,
)


def test_request_budget_allows_zero_cost_local_and_expanded_limits():
    local = RequestBudget(
        input_usd_per_million=0.0,
        output_usd_per_million=0.0,
        max_cost_usd=0.0,
        max_tokens=16384,
        max_requests=120,
        request_timeout_seconds=600,
    )
    assert local.max_tokens == 16384
    assert local.max_requests == 120

    with pytest.raises(ValueError, match="max_cost_usd may be 0 only when token rates are 0"):
        RequestBudget(input_usd_per_million=0.2, output_usd_per_million=0.5, max_cost_usd=0.0)


def test_captured_call_rejects_misaligned_vllm_token_id_logprobs():
    completion = {
        "id": "gen-1",
        "prompt_token_ids": [1, 2],
        "choices": [
            {
                "finish_reason": "stop",
                "token_ids": [10, 20],
                "logprobs": {
                    "content": [
                        {"token": "token_id:10", "logprob": -0.1},
                        {"token": "token_id:99", "logprob": -0.2},
                    ]
                },
            }
        ],
    }
    mismatched = _captured_call(1, completion)
    assert mismatched is not None
    assert mismatched.logprobs == "incomplete"
    assert mismatched.completion_logprobs is None

    completion["choices"][0]["logprobs"]["content"][1]["token"] = "token_id:20"
    aligned = _captured_call(1, completion)
    assert aligned is not None
    assert aligned.logprobs == "returned"
    assert aligned.completion_logprobs == [-0.1, -0.2]


def test_provider_relay_rejects_file_url_media_parts() -> None:
    budget = RequestBudget(input_usd_per_million=0.0, output_usd_per_million=0.0, max_cost_usd=0.0)
    provider = CompatibleProvider(base_url="http://127.0.0.1:8000/v1", api_key_env="K")
    records: list[dict] = []
    relay = ProviderRelay(budget, provider, "m", "k", httpx.AsyncClient(), records.append)
    refused = relay.refusal(
        "chat",
        {
            "model": "m",
            "messages": [
                {
                    "role": "user",
                    "content": [{"type": "file_url", "file_url": {"url": "https://example/f.pdf"}}],
                }
            ],
        },
    )
    assert refused is not None and refused.status_code == 400
    assert records[-1]["reason"] == "media"


def test_check_mounts_blocks_capture_directory_and_keep_agent_folder_skips_symlinks(tmp_path: Path):
    external = tmp_path / "ext"
    external.mkdir()
    spec = AgentContainer(
        image="overnight-agent-base",
        mounts=[ContainerMount(source=str(external), target=CAPTURE_DIRECTORY)],
    )
    # Only check the reserved-target rejection when external does not overlap temp/repo.
    # For tmp_path under gettempdir, external is a child of temp, so _overlaps(source, repo) is False
    # and source != temp, so check_mounts reaches the reserved target check!
    with pytest.raises(ContainerUnavailable, match="reserved"):
        check_mounts(spec)

    src = tmp_path / "src"
    src.mkdir()
    (src / "good.txt").write_text("ok", encoding="utf-8")
    os.symlink("/etc/hosts", src / "escape-link")
    dst = tmp_path / "kept"
    keep_agent_folder(src, dst)
    assert (dst / "good.txt").read_text(encoding="utf-8") == "ok"
    assert not (dst / "escape-link").exists()
    assert not (dst / "escape-link").is_symlink()
    assert dst.with_suffix(".copy-errors.txt").exists()


def test_host_bind_address_respects_env_override(monkeypatch):
    monkeypatch.setenv("OVERNIGHT_HOST_BIND_IP", "172.17.0.1")
    assert host_bind_address() == "172.17.0.1"


def test_feather_budget_computes_cost_when_cost_usd_omitted():
    pytest.importorskip("overnight_feather")
    from overnight_feather.provider import Budget, Pricing

    budget = Budget(
        limit=1.0, pricing=Pricing(input_usd_per_million=0.0, output_usd_per_million=0.0)
    )
    fake_result = SimpleNamespace(
        usage=SimpleNamespace(prompt_tokens=100, completion_tokens=50, cost_usd=None)
    )
    budget.charge(fake_result)
    assert budget.spent == 0.0
    assert budget.meter.usage.calls == 1
    assert budget.meter.usage.input_tokens == 100
    assert budget.meter.usage.output_tokens == 50

    priced = Budget(
        limit=1.0, pricing=Pricing(input_usd_per_million=1.0, output_usd_per_million=2.0)
    )
    priced.charge(fake_result)
    assert priced.spent == pytest.approx((100 * 1.0 + 50 * 2.0) / 1_000_000)


def test_opencode_options_supports_chat_api_mode(tmp_path: Path):
    pytest.importorskip("overnight_opencode")
    from overnight_opencode.launch import OPENAI_COMPATIBLE_CHAT_PACKAGE, _settings
    from overnight_opencode.options import OpenCodeOptions

    opts = OpenCodeOptions(
        runtime=tmp_path,
        provider=CompatibleProvider(base_url="http://127.0.0.1:8000/v1", api_key_env="K"),
        api="chat",
        input_usd_per_million=0.0,
        output_usd_per_million=0.0,
        max_cost_usd=0.0,
    )
    ctx = SimpleNamespace(operations={})
    settings = _settings(ctx, opts, "http://127.0.0.1:9999/v1")
    assert settings["providers"]["overnight"]["package"] == OPENAI_COMPATIBLE_CHAT_PACKAGE


def test_provider_relay_meters_non_streaming_json_responses():
    async def run():
        async def completions(request: Request):
            return JSONResponse(
                {
                    "id": "gen-nonstream",
                    "object": "chat.completion",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}}],
                    "usage": {"prompt_tokens": 11, "completion_tokens": 7, "cost": 0.0},
                }
            )

        app = Starlette(routes=[Route("/v1/chat/completions", completions, methods=["POST"])])
        meter = UsageMeter(target=None)
        records: list[dict] = []
        async with serve_http(app) as upstream_url:
            budget = RequestBudget(
                input_usd_per_million=0.0, output_usd_per_million=0.0, max_cost_usd=0.0
            )
            provider = CompatibleProvider(base_url=f"{upstream_url}/v1", api_key_env="K")
            async with httpx.AsyncClient() as client:
                relay = ProviderRelay(
                    budget, provider, "m", "k", client, records.append, meter=meter
                )
                async with serve_http(relay.app) as relay_url:
                    res = await client.post(
                        f"{relay_url}/v1/chat/completions",
                        json={"model": "m", "messages": [{"role": "user", "content": "hi"}]},
                        headers={"Authorization": f"Bearer {relay.token}"},
                    )
                    assert res.status_code == 200
        return meter.usage

    usage = anyio.run(run)
    assert usage.calls == 1
    assert usage.input_tokens == 11
    assert usage.output_tokens == 7
    assert usage.cost_usd == 0.0


def test_egress_proxy_policy_bind_alias_fails_closed_when_unresolvable() -> None:
    import pytest

    from overnight.execution.egress_proxy import _resolve_bind_host

    with pytest.raises(RuntimeError, match="could not be resolved"):
        _resolve_bind_host(None, "nonexistent.invalid.overnight.alias")
