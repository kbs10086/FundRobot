from __future__ import annotations

import json
import re
import time
from typing import Any, Protocol

import httpx
from pydantic import BaseModel, ValidationError

from fund_shadow.config import LLMConfig
from fund_shadow.interfaces import OutputModel
from fund_shadow.schemas import RunAuditLog, utc_now


class LLMError(RuntimeError):
    """OpenAI 兼容客户端的基础异常。"""


class LLMTransportError(LLMError):
    """网络请求在重试后仍失败。"""


class LLMResponseError(LLMError):
    """服务端返回不可用的 HTTP 响应或响应结构。"""


class BranchBlockedError(LLMError):
    """模型输出在两次修复后仍未通过校验。"""

    def __init__(
        self,
        message: str = "模型输出在两次修复后仍未通过校验",
        *,
        run_id: str = "",
        agent: str = "",
        stage: str = "",
        validation_errors: list[str] | None = None,
    ) -> None:
        self.run_id = run_id
        self.agent = agent
        self.stage = stage
        self.validation_errors = validation_errors or []
        detail = "; ".join(self.validation_errors)
        super().__init__(f"{message}（run_id={run_id}, agent={agent}, stage={stage}）：{detail}")


class AuditStore(Protocol):
    def save_audit(self, audit: RunAuditLog) -> RunAuditLog:
        raise NotImplementedError


class OpenAICompatibleClient:
    def __init__(
        self,
        config: LLMConfig,
        store: AuditStore,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self._client = httpx.Client(
            timeout=config.timeout_seconds,
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> OpenAICompatibleClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def call_json(
        self,
        *,
        run_id: str,
        agent: str,
        stage: str,
        system_prompt: str,
        user_prompt: str,
        output_model: type[OutputModel],
    ) -> OutputModel:
        system_prompt = self._redact(system_prompt)
        user_prompt = self._redact(user_prompt)
        if self.config.merge_system:
            messages = [
                {
                    "role": "user",
                    "content": f"{system_prompt}\n\n{user_prompt}",
                }
            ]
        else:
            messages = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ]

        for repair_count in range(3):
            started_at = utc_now()
            try:
                response = self._request(messages)
                raw_output = self._redact(self._extract_content(response))
            except (LLMTransportError, LLMResponseError) as exc:
                error = self._redact(str(exc))
                self._save_audit(
                    run_id=run_id,
                    agent=agent,
                    stage=stage,
                    repair_count=repair_count,
                    raw_output="",
                    parsed_result=None,
                    validation_errors=[error],
                    status="failed",
                    started_at=started_at,
                )
                raise

            parsed: Any = None
            try:
                parsed = self._extract_json(raw_output)
                result = self._validate_output(parsed, output_model)
            except (ValueError, ValidationError) as exc:
                error = self._format_validation_error(exc)
                is_final = repair_count == 2
                self._save_audit(
                    run_id=run_id,
                    agent=agent,
                    stage=stage,
                    repair_count=repair_count,
                    raw_output=raw_output,
                    parsed_result=parsed if isinstance(parsed, dict) else None,
                    validation_errors=[error],
                    status="blocked" if is_final else "retrying",
                    started_at=started_at,
                )
                if is_final:
                    raise BranchBlockedError(
                        run_id=run_id,
                        agent=agent,
                        stage=stage,
                        validation_errors=[error],
                    ) from exc
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "上一次原始输出如下：\n"
                            f"{raw_output}\n\n"
                            f"{self._repair_prompt(error, output_model)}"
                        ),
                    }
                )
                continue

            self._save_audit(
                run_id=run_id,
                agent=agent,
                stage=stage,
                repair_count=repair_count,
                raw_output=raw_output,
                parsed_result=result.model_dump(mode="json"),
                validation_errors=[],
                status="ok",
                started_at=started_at,
            )
            return result

        raise AssertionError("修复循环必须在三次尝试内返回结果或抛出异常")

    def _request(self, messages: list[dict[str, str]]) -> httpx.Response:
        payload: dict[str, Any] = {
            "model": self.config.model,
            "messages": messages,
        }
        payload.update(self.config.extra_params)
        url = f"{self.config.base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.config.api_key.get_secret_value()}"
        }
        retryable_statuses = {408, 409, 425, 429, 500, 502, 503, 504}

        for network_attempt in range(self.config.network_retries + 1):
            try:
                response = self._client.post(url, json=payload, headers=headers)
            except httpx.RequestError as exc:
                if network_attempt < self.config.network_retries:
                    self._backoff(network_attempt)
                    continue
                raise LLMTransportError(
                    f"网络请求在 {network_attempt + 1} 次尝试后失败: {self._redact(str(exc))}"
                ) from exc

            if response.status_code in retryable_statuses:
                if network_attempt < self.config.network_retries:
                    self._backoff(network_attempt)
                    continue
                detail = self._redact(response.text[:2000])
                raise LLMTransportError(
                    f"可重试 HTTP {response.status_code} 在 "
                    f"{network_attempt + 1} 次尝试后仍失败: {detail}"
                )
            if response.is_error:
                detail = self._redact(response.text[:2000])
                raise LLMResponseError(
                    f"LLM 服务返回 HTTP {response.status_code}: {detail}"
                )
            return response

        raise AssertionError("网络重试循环必须返回响应或抛出异常")

    @staticmethod
    def _backoff(network_attempt: int) -> None:
        time.sleep(min(0.5 * (2**network_attempt), 30.0))

    @staticmethod
    def _extract_content(response: httpx.Response) -> str:
        try:
            payload = response.json()
        except (json.JSONDecodeError, ValueError) as exc:
            raise LLMResponseError("LLM 服务响应不是合法 JSON") from exc
        try:
            content = payload["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMResponseError("LLM 服务响应缺少 choices[0].message.content") from exc
        if content is None:
            return ""
        if not isinstance(content, str):
            raise LLMResponseError("choices[0].message.content 必须是字符串")
        return content

    @staticmethod
    def _extract_json(raw_output: str) -> Any:
        text = raw_output.strip()
        fenced = re.search(
            r"```(?:json)?[\t ]*\r?\n?(.*?)```",
            text,
            flags=re.IGNORECASE | re.DOTALL,
        )
        if fenced:
            text = fenced.group(1).strip()
        try:
            return json.loads(
                text,
                parse_constant=lambda value: (_ for _ in ()).throw(
                    ValueError(f"JSON 不允许常量 {value}")
                ),
            )
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"JSON 解析失败: {exc.msg}（第 {exc.lineno} 行，第 {exc.colno} 列）"
            ) from exc

    @staticmethod
    def _validate_output(
        parsed: Any,
        output_model: type[OutputModel],
    ) -> OutputModel:
        if not isinstance(parsed, dict):
            raise ValueError("JSON 顶层必须是对象")
        serialized = json.dumps(parsed, ensure_ascii=False, allow_nan=False)
        return output_model.model_validate_json(serialized, strict=True)

    @staticmethod
    def _format_validation_error(exc: ValueError) -> str:
        if isinstance(exc, ValidationError):
            details = []
            for error in exc.errors():
                location = ".".join(str(part) for part in error["loc"]) or "<root>"
                details.append(f"{location}: {error['msg']} [{error['type']}]")
            return "Pydantic 严格校验失败: " + "; ".join(details)
        return str(exc)

    @staticmethod
    def _repair_prompt(error: str, output_model: type[BaseModel]) -> str:
        schema = json.dumps(
            output_model.model_json_schema(),
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return (
            "上一次输出未通过校验。具体错误如下：\n"
            f"{error}\n"
            "请修正全部错误，仅返回一个符合以下 JSON Schema 的 JSON 对象，"
            "不要返回 Markdown 代码围栏或解释。\n"
            f"JSON Schema：{schema}"
        )

    def _redact(self, value: str) -> str:
        secret = self.config.api_key.get_secret_value()
        return value.replace(secret, "[REDACTED]")

    def _save_audit(
        self,
        *,
        run_id: str,
        agent: str,
        stage: str,
        repair_count: int,
        raw_output: str,
        parsed_result: dict[str, Any] | None,
        validation_errors: list[str],
        status: str,
        started_at: Any,
    ) -> None:
        self.store.save_audit(
            RunAuditLog(
                run_id=run_id,
                agent=agent,
                stage=stage,
                attempt=repair_count + 1,
                raw_output=self._redact(raw_output),
                parsed_result=parsed_result,
                repair_count=repair_count,
                validation_errors=[self._redact(error) for error in validation_errors],
                status=status,
                started_at=started_at,
                finished_at=utc_now(),
            )
        )
