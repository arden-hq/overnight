from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator

from overnight.adapters.provider import (
    DEFAULT_INPUT_USD_PER_MILLION,
    DEFAULT_MODEL,
    DEFAULT_OUTPUT_USD_PER_MILLION,
    Provider,
)
from overnight.adapters.provider_relay import RequestBudget
from overnight.domain.contracts import Contract

type BuiltinPermission = Literal["read", "edit", "shell", "task", "subagent"]


class NativeProfile(Contract):
    allow: list[BuiltinPermission] = Field(default_factory=list)
    skills: list[Path] = Field(default_factory=list)
    full_native_tools: bool = True


class OpenCodeOptions(RequestBudget):
    runtime: Path = Field(strict=False)
    provider: Provider = "openrouter"
    api: Literal["responses", "chat"] = "responses"
    model: str = f"overnight/{DEFAULT_MODEL}"
    input_usd_per_million: float = Field(default=DEFAULT_INPUT_USD_PER_MILLION, ge=0)
    output_usd_per_million: float = Field(default=DEFAULT_OUTPUT_USD_PER_MILLION, ge=0)
    native: NativeProfile = Field(default_factory=NativeProfile)

    @field_validator("model")
    @classmethod
    def require_provider_selector(cls, value: str) -> str:
        if "/" not in value:
            raise ValueError("model must use OpenCode's provider/model selector")
        return value

    @property
    def upstream_model(self) -> str:
        return self.model.split("/", 1)[1]
