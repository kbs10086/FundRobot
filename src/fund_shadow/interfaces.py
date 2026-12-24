from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any, Protocol, TypeVar

from pydantic import BaseModel

from fund_shadow.schemas import (
    DailyMonitorMetrics,
    FundNav,
    PortfolioCandidate,
    PortfolioMetrics,
    PortfolioVersion,
    PriceBar,
    ReportArtifact,
    Snapshot,
    TaskRequest,
)


OutputModel = TypeVar("OutputModel", bound=BaseModel)


class JsonLLMClient(Protocol):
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
        raise NotImplementedError


class MarketDataProvider(Protocol):
    def build_snapshot(self, request: TaskRequest) -> Snapshot:
        raise NotImplementedError

    def get_monitor_data(
        self,
        version: PortfolioVersion,
        monitor_date: date,
    ) -> tuple[list[PriceBar], list[FundNav]]:
        raise NotImplementedError


class PythonSandbox(Protocol):
    def execute(
        self,
        script: str,
        input_data: dict[str, Any],
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        raise NotImplementedError


class QuantEngine(Protocol):
    def evaluate_candidate(
        self,
        snapshot: Snapshot,
        candidate: PortfolioCandidate,
    ) -> PortfolioMetrics:
        raise NotImplementedError

    def calculate_daily_residual(
        self,
        version: PortfolioVersion,
        prices: list[PriceBar],
        fund_nav: list[FundNav],
        previous: DailyMonitorMetrics | None = None,
        monitor_date: date | None = None,
    ) -> DailyMonitorMetrics:
        raise NotImplementedError

    def optimize_weights(
        self,
        snapshot: Snapshot,
        anchor: PortfolioCandidate,
        *,
        max_stock_weight: float = 1.0,
        anchor_regularization: float = 0.01,
        cash_regularization: float = 0.01,
        iterations: int = 3000,
    ) -> dict[str, Any]:
        raise NotImplementedError


class VirtualLedger(Protocol):
    def freeze(
        self,
        run_id: str,
        snapshot: Snapshot,
        candidate: PortfolioCandidate,
        initial_capital: float,
    ) -> PortfolioVersion:
        raise NotImplementedError


class ReportWriter(Protocol):
    def write(
        self,
        run_id: str,
        report_type: str,
        title: str,
        markdown: str,
        output_dir: Path,
        attachments: list[str] | None = None,
    ) -> ReportArtifact:
        raise NotImplementedError
