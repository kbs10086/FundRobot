from __future__ import annotations

from datetime import date
from pathlib import Path

from rich.prompt import Prompt
from typer.testing import CliRunner

from fund_shadow import cli
from fund_shadow.schemas import TaskRequest


def test_parse_capital_units_and_blank() -> None:
    assert cli._parse_optional_capital("") is None
    assert cli._parse_optional_capital("50万") == 500_000
    assert cli._parse_optional_capital("1,200,000") == 1_200_000
    assert cli._parse_optional_capital("1.5亿") == 150_000_000


def test_interactive_autonomous_collects_one_natural_language_request(
    monkeypatch,
):
    answers = iter(
        [
            "我想用50万元投资银行和消费行业，偏好低波动、分散，"
            "最多10只，不模仿基金，截至2026-12-18。",
        ]
    )
    prompts: list[str] = []

    def fake_ask(prompt: str, **kwargs: object) -> str:
        prompts.append(str(prompt))
        return next(answers)

    captured: list[TaskRequest] = []
    monkeypatch.setattr(Prompt, "ask", fake_ask)
    monkeypatch.setattr(
        cli, "_execute_research", lambda **kwargs: captured.append(kwargs["request"])
    )

    cli._interactive_autonomous_research()

    assert len(captured) == 1
    request = captured[0]
    assert request.task_mode == "portfolio_build"
    assert request.user_request_text and "50万元" in request.user_request_text
    assert request.universe == []
    assert request.reference_fund_code is None
    assert request.target_fund_code is None
    assert len(prompts) == 1
    assert "投资需求" in prompts[0]


def test_interactive_autonomous_reference_fund_is_parsed_later_by_director(
    monkeypatch,
):
    answers = iter(
        [
            "想模仿公募基金000039的风格，可用资金50万元，成长动量，可接受中等波动。",
        ]
    )
    prompts: list[str] = []

    def fake_ask(prompt: str, **kwargs: object) -> str:
        prompts.append(str(prompt))
        return next(answers)

    captured: list[TaskRequest] = []
    monkeypatch.setattr(Prompt, "ask", fake_ask)
    monkeypatch.setattr(
        cli, "_execute_research", lambda **kwargs: captured.append(kwargs["request"])
    )

    cli._interactive_autonomous_research()

    assert len(captured) == 1
    request = captured[0]
    assert request.reference_fund_code is None
    assert request.universe == []
    assert "000039" in (request.user_request_text or "")
    assert len(prompts) == 1


def test_build_request_portfolio_build_can_use_reference_fund_without_target_fund():
    request = cli._build_request(
        task_mode="portfolio_build",
        fund_code="000001",
        reference_fund_code="000039",
        universe="",
        available_capital=300_000,
        strategy_template="低波动",
        investment_scope="消费",
        volatility_tolerance="低",
        investment_notes="测试",
        as_of="2026-12-18",
    )

    assert request.target_fund_code is None
    assert request.reference_fund_code == "000039"
    assert request.available_capital == 300_000
    assert request.initial_capital == 300_000
    assert request.universe == []
    assert request.investment_scope == "消费"


def test_build_request_portfolio_build_accepts_natural_language_only():
    request = cli._build_request(
        task_mode="portfolio_build",
        fund_code="",
        universe="",
        user_request_text="用50万元投资银行，低波动，不模仿基金",
        as_of="2026-12-18",
    )

    assert request.target_fund_code is None
    assert request.reference_fund_code is None
    assert request.universe == []
    assert request.user_request_text == "用50万元投资银行，低波动，不模仿基金"


def test_advise_cli_accepts_natural_language_request_without_stock_codes(monkeypatch):
    captured: list[TaskRequest] = []
    monkeypatch.setattr(
        cli,
        "_execute_research",
        lambda **kwargs: captured.append(kwargs["request"]),
    )

    result = CliRunner().invoke(
        cli.app,
        [
            "advise",
            "--request",
            "我想用50万元投资银行和消费行业，偏好低波动，不模仿基金",
            "--as-of",
            "2026-12-18",
        ],
    )

    assert result.exit_code == 0, result.output
    assert len(captured) == 1
    request = captured[0]
    assert request.task_mode == "portfolio_build"
    assert request.universe == []
    assert request.reference_fund_code is None
    assert "银行和消费行业" in (request.user_request_text or "")
