from __future__ import annotations

import json
import os
from typing import Any, Mapping

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator


class LLMConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True)

    base_url: str
    model: str
    api_key: SecretStr
    timeout_seconds: float = Field(default=60.0, gt=0, allow_inf_nan=False)
    network_retries: int = Field(default=2, ge=0)
    merge_system: bool = False
    extra_params: dict[str, Any] = Field(default_factory=dict)

    @field_validator("base_url")
    @classmethod
    def validate_base_url(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        if not value:
            raise ValueError("LLM_BASE_URL 不能为空")
        return value

    @field_validator("model")
    @classmethod
    def validate_model(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("LLM_MODEL 不能为空")
        return value

    @field_validator("api_key")
    @classmethod
    def validate_api_key(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value():
            raise ValueError("LLM_API_KEY 不能为空")
        return value

    @field_validator("extra_params")
    @classmethod
    def validate_extra_params(cls, value: dict[str, Any]) -> dict[str, Any]:
        reserved = {"model", "messages", "api_key", "authorization"}
        conflicts = sorted(key for key in value if key.lower() in reserved)
        if conflicts:
            raise ValueError(f"LLM_EXTRA_PARAMS 包含保留字段: {', '.join(conflicts)}")
        return value

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> LLMConfig:
        if environ is None:
            file_values = {key: value for key, value in dotenv_values(".env").items() if value is not None}
            values: Mapping[str, str] = {**file_values, **os.environ}
        else:
            values = environ
        timeout_text = values.get("LLM_TIMEOUT_SECONDS", "60")
        retries_text = values.get("LLM_NETWORK_RETRIES", "2")
        extra_text = values.get("LLM_EXTRA_PARAMS", "{}").strip() or "{}"

        try:
            timeout_seconds = float(timeout_text)
        except ValueError as exc:
            raise ValueError("LLM_TIMEOUT_SECONDS 必须是数字") from exc
        try:
            network_retries = int(retries_text)
        except ValueError as exc:
            raise ValueError("LLM_NETWORK_RETRIES 必须是整数") from exc
        try:
            extra_params = json.loads(extra_text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"LLM_EXTRA_PARAMS 必须是合法 JSON 对象: {exc.msg}") from exc
        if not isinstance(extra_params, dict):
            raise ValueError("LLM_EXTRA_PARAMS 必须是 JSON 对象")

        return cls(
            base_url=values.get("LLM_BASE_URL", ""),
            model=values.get("LLM_MODEL", ""),
            api_key=values.get("LLM_API_KEY", ""),
            timeout_seconds=timeout_seconds,
            network_retries=network_retries,
            merge_system=_parse_bool(values.get("LLM_MERGE_SYSTEM", "false")),
            extra_params=extra_params,
        )


def _parse_bool(value: str) -> bool:
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError("LLM_MERGE_SYSTEM 必须是 true 或 false")
