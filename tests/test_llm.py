from __future__ import annotations

import json

import httpx
import pytest
from pydantic import BaseModel, ConfigDict

import fund_shadow.llm as llm_module
from fund_shadow.config import LLMConfig
from fund_shadow.llm import BranchBlockedError, OpenAICompatibleClient
from fund_shadow.storage import SQLiteStore


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: int


class TextAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: str


def make_config(**overrides: object) -> LLMConfig:
    values: dict[str, object] = {
        "base_url": "https://llm.example.test/v1",
        "model": "test-model",
        "api_key": "sk-test-secret",
        "network_retries": 0,
    }
    values.update(overrides)
    return LLMConfig.model_validate(values)


def chat_response(content: str, status_code: int = 200) -> httpx.Response:
    return httpx.Response(
        status_code,
        json={"choices": [{"message": {"content": content}}]},
    )


def call_answer(client: OpenAICompatibleClient) -> Answer:
    return client.call_json(
        run_id="RUN-test",
        agent="test_agent",
        stage="test_stage",
        system_prompt="返回规定结构。",
        user_prompt="给出结果。",
        output_model=Answer,
    )


def test_from_env_reads_explicit_settings() -> None:
    config = LLMConfig.from_env(
        {
            "LLM_BASE_URL": "https://env.example.test/v1/",
            "LLM_MODEL": "env-model",
            "LLM_API_KEY": "env-secret",
            "LLM_TIMEOUT_SECONDS": "12.5",
            "LLM_NETWORK_RETRIES": "4",
            "LLM_MERGE_SYSTEM": "true",
            "LLM_EXTRA_PARAMS": '{"temperature":0.25,"max_tokens":128}',
        }
    )

    assert config.base_url == "https://env.example.test/v1"
    assert config.model == "env-model"
    assert config.api_key.get_secret_value() == "env-secret"
    assert config.timeout_seconds == 12.5
    assert config.network_retries == 4
    assert config.merge_system is True
    assert config.extra_params == {"temperature": 0.25, "max_tokens": 128}


def test_from_env_loads_dotenv_with_process_environment_precedence(
    tmp_path: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for key in ("LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY", "LLM_MERGE_SYSTEM"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("LLM_MODEL", "process-model")
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(
        "LLM_BASE_URL=https://dotenv.example.test/v1\n"
        "LLM_MODEL=file-model\n"
        "LLM_API_KEY=file-secret\n"
        "LLM_MERGE_SYSTEM=true\n",
        encoding="utf-8",
    )

    config = LLMConfig.from_env()

    assert config.base_url == "https://dotenv.example.test/v1"
    assert config.model == "process-model"
    assert config.api_key.get_secret_value() == "file-secret"
    assert config.merge_system is True


def test_success_parses_fence_and_sends_only_required_fields(tmp_path: object) -> None:
    requests: list[dict[str, object]] = []
    authorization: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        authorization.append(request.headers.get("Authorization"))
        return chat_response("```json\n{\"value\": 7}\n```")

    store = SQLiteStore(str(tmp_path) + "/audit.db")
    with OpenAICompatibleClient(
        make_config(), store, transport=httpx.MockTransport(handler)
    ) as client:
        result = call_answer(client)

    assert result.value == 7
    assert len(requests) == 1
    assert set(requests[0]) == {"model", "messages"}
    assert requests[0]["messages"] == [
        {"role": "system", "content": "返回规定结构。"},
        {"role": "user", "content": "给出结果。"},
    ]
    assert authorization == ["Bearer sk-test-secret"]
    audits = store.list_audits("RUN-test")
    assert len(audits) == 1
    assert audits[0].status == "ok"
    assert audits[0].repair_count == 0
    assert audits[0].parsed_result == {"value": 7}
    assert audits[0].raw_output == "```json\n{\"value\": 7}\n```"
    store.close()


def test_explicit_extra_params_are_forwarded(tmp_path: object) -> None:
    bodies: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return chat_response('{"value": 9}')

    store = SQLiteStore(str(tmp_path) + "/audit.db")
    config = make_config(
        extra_params={
            "temperature": 0.0,
            "response_format": {"type": "json_object"},
            "max_tokens": 64,
        }
    )
    with OpenAICompatibleClient(
        config, store, transport=httpx.MockTransport(handler)
    ) as client:
        call_answer(client)

    assert bodies[0]["temperature"] == 0.0
    assert bodies[0]["response_format"] == {"type": "json_object"}
    assert bodies[0]["max_tokens"] == 64
    store.close()


def test_merge_system_combines_it_into_first_user_message(tmp_path: object) -> None:
    bodies: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return chat_response('{"value": 3}')

    store = SQLiteStore(str(tmp_path) + "/audit.db")
    with OpenAICompatibleClient(
        make_config(merge_system=True),
        store,
        transport=httpx.MockTransport(handler),
    ) as client:
        call_answer(client)

    assert bodies[0]["messages"] == [
        {"role": "user", "content": "返回规定结构。\n\n给出结果。"}
    ]
    store.close()


def test_exactly_two_repairs_then_blocked_with_detailed_feedback(tmp_path: object) -> None:
    bodies: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return chat_response('{"value": "not-an-integer"}')

    store = SQLiteStore(str(tmp_path) + "/audit.db")
    with OpenAICompatibleClient(
        make_config(), store, transport=httpx.MockTransport(handler)
    ) as client:
        with pytest.raises(BranchBlockedError) as caught:
            call_answer(client)

    assert len(bodies) == 3
    assert [len(body["messages"]) for body in bodies] == [2, 3, 4]
    assert all(
        message["role"] in {"system", "user"}
        for body in bodies
        for message in body["messages"]
    )
    for repair_request in bodies[1:]:
        feedback = repair_request["messages"][-1]["content"]
        assert "Pydantic 严格校验失败" in feedback
        assert "value" in feedback
        assert "int" in feedback
        assert "JSON Schema" in feedback
    assert caught.value.validation_errors
    audits = store.list_audits("RUN-test")
    assert [audit.status for audit in audits] == ["retrying", "retrying", "blocked"]
    assert [audit.attempt for audit in audits] == [1, 2, 3]
    assert [audit.repair_count for audit in audits] == [0, 1, 2]
    assert all(audit.validation_errors for audit in audits)
    assert audits[-1].parsed_result == {"value": "not-an-integer"}
    store.close()


def test_api_key_never_enters_prompt_body_or_audit_and_output_is_redacted(
    tmp_path: object,
) -> None:
    bodies: list[dict[str, object]] = []
    secret = "sk-test-secret"

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return chat_response(json.dumps({"value": f"泄露 {secret}"}))

    store = SQLiteStore(str(tmp_path) + "/audit.db")
    config = make_config()
    with OpenAICompatibleClient(
        config, store, transport=httpx.MockTransport(handler)
    ) as client:
        result = client.call_json(
            run_id="RUN-test",
            agent="test_agent",
            stage="test_stage",
            system_prompt="系统提示",
            user_prompt=f"不要传播 {secret}",
            output_model=TextAnswer,
        )

    assert secret not in json.dumps(bodies, ensure_ascii=False)
    assert secret not in repr(config)
    assert result.value == "泄露 [REDACTED]"
    audit = store.list_audits("RUN-test")[0]
    assert secret not in audit.raw_output
    assert secret not in json.dumps(audit.parsed_result, ensure_ascii=False)
    assert "[REDACTED]" in audit.raw_output
    store.close()


def test_network_timeout_and_rate_limit_use_exponential_backoff(
    tmp_path: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = 0
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ReadTimeout("timed out", request=request)
        if attempts == 2:
            return chat_response("busy", status_code=429)
        return chat_response('{"value": 11}')

    monkeypatch.setattr(llm_module.time, "sleep", sleeps.append)
    store = SQLiteStore(str(tmp_path) + "/audit.db")
    with OpenAICompatibleClient(
        make_config(network_retries=2),
        store,
        transport=httpx.MockTransport(handler),
    ) as client:
        result = call_answer(client)

    assert result.value == 11
    assert attempts == 3
    assert sleeps == [0.5, 1.0]
    store.close()
