from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex[:12]}"


TaskMode = Literal["fund_shadow", "portfolio_build"]
RunStatus = Literal[
    "created",
    "running",
    "waiting_input",
    "completed",
    "blocked",
    "failed",
]
AgentStatus = Literal["ok", "needs_more_data", "needs_revision", "blocked"]


class ContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True)


class DateWindow(ContractModel):
    start: date
    end: date

    @model_validator(mode="after")
    def validate_order(self) -> DateWindow:
        if self.start > self.end:
            raise ValueError("窗口开始日期不能晚于结束日期")
        return self


class TaskRequest(ContractModel):
    task_mode: TaskMode = "fund_shadow"
    target_fund_code: str | None = None
    target_fund_name: str | None = None
    reference_fund_code: str | None = None
    universe: list[str] = Field(default_factory=list)
    strategy_template: str | None = None
    investment_scope: str | None = None
    available_capital: float | None = Field(default=None, gt=0)
    volatility_tolerance: str | None = None
    investment_notes: str | None = None
    # 2.0：主持人在 intake 阶段解析的自然语言需求。
    # 结构化字段继续保留，供非交互命令和旧调用方使用。
    user_request_text: str | None = Field(default=None, max_length=4000)
    as_of: date
    fit_window: DateWindow
    validation_window: DateWindow | None = None
    monitor_start: date | None = None
    lookback_trading_days: int = Field(default=90, ge=20, le=250)
    max_stock_weight: float = Field(default=0.2, ge=0, le=1)
    cash_range: tuple[float, float] = (0.0, 1.0)
    initial_capital: float = Field(default=1_000_000, gt=0)

    @model_validator(mode="after")
    def validate_request(self) -> TaskRequest:
        if self.task_mode == "fund_shadow" and not self.target_fund_code:
            raise ValueError("fund_shadow 模式必须提供 target_fund_code")
        if (
            self.task_mode == "portfolio_build"
            and not self.universe
            and not self.reference_fund_code
            and not self.user_request_text
        ):
            raise ValueError(
                "portfolio_build 模式必须提供股票池、可模仿的公募基金代码或自然语言需求"
            )
        if self.fit_window.end > self.as_of:
            raise ValueError("拟合窗口不能使用 as_of 之后的数据")
        if self.validation_window and self.validation_window.end > self.as_of:
            raise ValueError("验证窗口不能使用 as_of 之后的数据")
        low, high = self.cash_range
        if not 0 <= low <= high <= 1:
            raise ValueError("cash_range 必须位于 0 到 1 且下界不高于上界")
        return self


class TargetFund(ContractModel):
    code: str
    name: str
    share_class: str | None = None


class TaskBrief(ContractModel):
    task_mode: TaskMode
    target_fund: TargetFund | None = None
    universe: list[str]
    strategy_template: str | None = None
    anchor_report_id: str | None = None
    data_snapshot_id: str
    as_of: date
    fit_window: DateWindow
    validation_window: DateWindow
    monitor_start: date
    constraints: dict[str, Any]
    proxy_policy: str
    candidate_count_per_agent: int = Field(default=1, ge=1, le=2)
    required_outputs: list[str] = Field(default_factory=list)


class ScoreCriterion(ContractModel):
    name: str
    weight: float = Field(ge=0, le=1)
    definition: str


class Scorecard(ContractModel):
    criteria: list[ScoreCriterion]
    tie_break: str

    @model_validator(mode="after")
    def validate_weights(self) -> Scorecard:
        if abs(sum(item.weight for item in self.criteria) - 1.0) > 1e-9:
            raise ValueError("评分表权重合计必须为 1")
        return self


class DisclosedHolding(ContractModel):
    symbol: str
    name: str | None = None
    weight: float = Field(ge=0, le=1)
    report_date: date
    availability_date: date
    report_id: str


class PriceBar(ContractModel):
    symbol: str
    trade_date: date
    close: float = Field(gt=0)
    adjusted: bool = True
    source: str | None = None


class FundNav(ContractModel):
    nav_date: date
    unit_nav: float = Field(gt=0)
    adjusted_nav: float | None = Field(default=None, gt=0)
    source: str | None = None


class IndexBar(ContractModel):
    """基准指数收盘点位。收益率由运行时按共同交易日计算，不存收益率以避免重复口径。"""

    index_code: str
    index_name: str | None = None
    trade_date: date
    close: float = Field(gt=0)
    source: str | None = None


class IndustryAllocation(ContractModel):
    industry: str
    weight: float = Field(ge=0, le=1)
    market_value: float | None = None
    report_date: date
    availability_date: date | None = None
    source: str | None = None


class BondHolding(ContractModel):
    bond_code: str | None = None
    bond_name: str | None = None
    weight: float = Field(ge=0, le=1)
    market_value: float | None = None
    report_date: date | None = None
    availability_date: date | None = None
    source: str | None = None


class AssetAllocation(ContractModel):
    asset_type: str
    weight: float = Field(ge=0, le=1)
    report_date: date | None = None
    availability_date: date | None = None
    source: str | None = None


class QualityCheck(ContractModel):
    name: str
    status: Literal["pass", "warn", "fail"]
    detail: str
    evidence_refs: list[str] = Field(default_factory=list)


class ScreeningCondition(ContractModel):
    """由 stock-selection skill 产出的可执行筛选条件。"""

    field: str
    operator: Literal[
        "in",
        "not_in",
        "eq",
        "ne",
        "gt",
        "gte",
        "lt",
        "lte",
        "between",
        "exists",
    ]
    value: Any = None
    executable: bool = True
    rationale: str = ""


class StockSelectionPlan(ContractModel):
    """把用户意图转成可执行条件的中间契约；无法执行的部分必须显式记录。"""

    intent_summary: str = ""
    candidate_universe: list[str] = Field(default_factory=list)
    conditions: list[ScreeningCondition] = Field(default_factory=list)
    target_holding_count: int | None = Field(default=None, ge=1, le=30)
    max_stock_weight: float | None = Field(default=None, gt=0, le=1)
    available_fields: list[str] = Field(default_factory=list)
    ambiguities: list[str] = Field(default_factory=list)
    data_limitations: list[str] = Field(default_factory=list)
    fallback_actions: list[str] = Field(default_factory=list)


class ParsedIntent(ContractModel):
    """研究总监对自然语言需求的解析结果，是 intake 的正式交接物。"""

    raw_text: str = ""
    summary: str = ""
    task_mode: TaskMode = "portfolio_build"
    reference_fund_code: str | None = None
    universe: list[str] = Field(default_factory=list)
    investment_scope: str | None = None
    selection_method: str | None = None
    available_capital: float | None = Field(default=None, gt=0)
    volatility_tolerance: str | None = None
    investment_notes: str | None = None
    as_of: date | None = None
    core_conditions: list[str] = Field(default_factory=list)
    constraints: dict[str, Any] = Field(default_factory=dict)
    ambiguities: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)


class DataRequest(ContractModel):
    """角色通过 ask 请求 data_researcher 补充指定数据。"""

    requester: str = ""
    dataset: str
    symbols: list[str] = Field(default_factory=list)
    fields: list[str] = Field(default_factory=list)
    start_date: date | None = None
    end_date: date | None = None
    reason: str = ""
    required: bool = True


class DataQuality(ContractModel):
    eligible: bool
    checks: list[QualityCheck] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    blockers: list[str] = Field(default_factory=list)
    coverage: float = Field(default=0, ge=0, le=1)


class Snapshot(ContractModel):
    snapshot_id: str = Field(default_factory=lambda: new_id("SNAP"))
    task_mode: TaskMode
    target_fund_code: str | None = None
    target_fund_name: str | None = None
    reference_fund_code: str | None = None
    reference_fund_name: str | None = None
    user_universe: list[str] = Field(default_factory=list)
    as_of: date
    fit_window: DateWindow
    validation_window: DateWindow
    holdings: list[DisclosedHolding] = Field(default_factory=list)
    latest_quarterly_holdings: list[DisclosedHolding] = Field(default_factory=list)
    stock_prices: list[PriceBar] = Field(default_factory=list)
    fund_nav: list[FundNav] = Field(default_factory=list)
    fund_type: str | None = None
    fund_benchmark: str | None = None
    investment_strategy: str | None = None
    investment_objective: str | None = None
    # 2.0：基金跟踪指数（如有）或默认中证500的基准收益数据。
    benchmark_index_code: str | None = None
    benchmark_index_name: str | None = None
    benchmark_index_source: str | None = None
    benchmark_index_is_default: bool = False
    benchmark_index_reason: str | None = None
    benchmark_index_prices: list[IndexBar] = Field(default_factory=list)
    # 通过 ask 补充的股票元数据/估值/基本面等，只保存 as_of 前可得数据。
    stock_metadata: dict[str, dict[str, Any]] = Field(default_factory=dict)
    additional_data: dict[str, Any] = Field(default_factory=dict)
    industry_allocation: list[IndustryAllocation] = Field(default_factory=list)
    bond_holdings: list[BondHolding] = Field(default_factory=list)
    asset_allocation: list[AssetAllocation] = Field(default_factory=list)
    stock_industries: dict[str, str] = Field(default_factory=dict)
    lookback_window: DateWindow | None = None
    complete_report_kind: str | None = None
    complete_report_id: str | None = None
    complete_report_availability_date: date | None = None
    latest_quarterly_report_id: str | None = None
    source: str = "AKShare"
    quality: DataQuality
    created_at: datetime = Field(default_factory=utc_now)

    @model_validator(mode="after")
    def validate_point_in_time(self) -> Snapshot:
        if any(holding.availability_date > self.as_of for holding in self.holdings):
            raise ValueError("快照包含 as_of 之后才可得持仓")
        if any(holding.availability_date > self.as_of for holding in self.latest_quarterly_holdings):
            raise ValueError("快照包含 as_of 之后才可得季报持仓")
        if any(
            item.availability_date is not None and item.availability_date > self.as_of
            for item in [*self.industry_allocation, *self.bond_holdings, *self.asset_allocation]
        ):
            raise ValueError("快照包含 as_of 之后才可得的行业、债券或资产配置数据")
        if any(bar.trade_date > self.as_of for bar in self.stock_prices):
            raise ValueError("快照包含 as_of 之后行情")
        if any(nav.nav_date > self.as_of for nav in self.fund_nav):
            raise ValueError("快照包含 as_of 之后净值")
        if any(bar.trade_date > self.as_of for bar in self.benchmark_index_prices):
            raise ValueError("快照包含 as_of 之后指数行情")
        return self


class PortfolioMetrics(ContractModel):
    daily_mse: float | None = Field(default=None, ge=0)
    total_return_gap: float | None = None
    shadow_total_return: float | None = None
    fund_total_return: float | None = None
    lookback_days: int = Field(default=0, ge=0)
    fit_rmse: float | None = Field(default=None, ge=0)
    validation_rmse: float | None = Field(default=None, ge=0)
    tracking_error: float | None = Field(default=None, ge=0)
    r_squared: float | None = None
    max_drawdown: float | None = Field(default=None, le=0)
    annualized_volatility: float | None = Field(default=None, ge=0)
    turnover: float | None = Field(default=None, ge=0)
    max_stock_weight: float | None = Field(default=None, ge=0, le=1)
    coverage: float | None = Field(default=None, ge=0, le=1)
    fit_return: float | None = None
    validation_return: float | None = None
    observation_count: int = Field(default=0, ge=0)


class PortfolioCandidate(ContractModel):
    candidate_id: str
    parent_candidate_id: str | None = None
    run_id: str = ""
    owner: str = ""
    task_mode: TaskMode
    anchor_report_id: str | None = None
    construction_parameters: dict[str, Any] = Field(default_factory=dict)
    stock_weights: dict[str, float] = Field(default_factory=dict)
    proxy_weights: dict[str, float] = Field(default_factory=dict)
    cash_weight: float = Field(default=0, ge=0, le=1)
    constraints_check: dict[str, Any] = Field(default_factory=dict)
    metrics: PortfolioMetrics | None = None
    rationale: str
    assumptions: list[str] = Field(default_factory=list)
    key_risks: list[str] = Field(default_factory=list)
    confidence: Literal["low", "medium", "high"] = "medium"
    evidence_refs: list[str] = Field(default_factory=list)

    @field_validator("stock_weights", "proxy_weights")
    @classmethod
    def validate_weights(cls, value: dict[str, float]) -> dict[str, float]:
        if any(not symbol.strip() for symbol in value):
            raise ValueError("证券代码不能为空")
        if any(weight < 0 or weight > 1 for weight in value.values()):
            raise ValueError("权重必须位于 0 到 1")
        return value

    @model_validator(mode="after")
    def validate_total_weight(self) -> PortfolioCandidate:
        total = sum(self.stock_weights.values()) + sum(self.proxy_weights.values()) + self.cash_weight
        if abs(total - 1.0) > 1e-6:
            raise ValueError(f"股票、代理和现金权重之和必须为 1，当前为 {total:.8f}")
        return self


class Critique(ContractModel):
    reviewer: str = ""
    target_candidate_id: str
    strength: str
    risk: str
    challenge: str
    evidence_refs: list[str] = Field(default_factory=list)


class Vote(ContractModel):
    voter: str = ""
    ranking: list[str]
    preferred: str
    reason: str

    @model_validator(mode="after")
    def validate_vote(self) -> Vote:
        if self.preferred not in self.ranking:
            raise ValueError("preferred 必须包含在 ranking 中")
        if len(set(self.ranking)) != len(self.ranking):
            raise ValueError("ranking 不得包含重复候选")
        return self


class RiskCheck(ContractModel):
    name: str
    status: Literal["pass", "warn", "fail"]
    severity: Literal["low", "medium", "high"]
    detail: str
    evidence_refs: list[str] = Field(default_factory=list)


class RiskIssue(ContractModel):
    severity: Literal["low", "medium", "high"]
    issue: str
    must_fix: bool
    evidence_refs: list[str] = Field(default_factory=list)


class CandidateRiskReview(ContractModel):
    candidate_id: str
    verdict: Literal["approve", "approve_with_conditions", "reject"]
    checks: list[RiskCheck] = Field(default_factory=list)
    issues: list[RiskIssue] = Field(default_factory=list)
    conditions: list[str] = Field(default_factory=list)


class MonitorAssessment(ContractModel):
    verdict: Literal["normal", "watch", "escalate", "block_alert"]
    data_quality_ok: bool
    reasons: list[str] = Field(default_factory=list)
    required_follow_up: list[str] = Field(default_factory=list)


class RiskReview(ContractModel):
    review_id: str = Field(default_factory=lambda: new_id("RISK"))
    run_id: str = ""
    stage: Literal["pre_selection", "monitor_review"]
    candidate_reviews: list[CandidateRiskReview] = Field(default_factory=list)
    overall_verdict: Literal["approve", "approve_with_conditions", "reject"] | None = None
    monitor_assessment: MonitorAssessment | None = None
    conditions: list[str] = Field(default_factory=list)
    evidence_refs: list[str] = Field(default_factory=list)
    blockers: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    risk_analysis: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_scope(self) -> RiskReview:
        if self.stage == "pre_selection" and self.overall_verdict is None:
            raise ValueError("pre_selection 必须给出 overall_verdict")
        if self.stage == "monitor_review" and self.monitor_assessment is None:
            raise ValueError("monitor_review 必须给出 monitor_assessment")
        return self


class AnchorAssessment(ContractModel):
    no_major_change: bool
    daily_mse: float | None = Field(default=None, ge=0)
    total_return_gap: float | None = None
    shadow_total_return: float | None = None
    fund_total_return: float | None = None
    lookback_days: int = Field(default=0, ge=0)
    threshold_daily_mse: float = Field(ge=0)
    threshold_total_return_gap: float = Field(ge=0)
    reasoning: str = ""


class DirectorDecision(ContractModel):
    selected_candidate_id: str | None = None
    selected_owner: str | None = None
    scores: dict[str, dict[str, float]] = Field(default_factory=dict)
    votes: dict[str, str] = Field(default_factory=dict)
    dissent: list[str] = Field(default_factory=list)
    conditions: list[str] = Field(default_factory=list)
    freeze: bool = False


class DirectorMonitorReview(ContractModel):
    action: Literal["observe", "watch", "convene_committee", "recalibrate", "block_alert"]
    reason: str
    evidence_refs: list[str] = Field(default_factory=list)


class PortfolioVersion(ContractModel):
    version_id: str = Field(default_factory=lambda: new_id("VER"))
    run_id: str
    snapshot_id: str
    candidate_id: str
    frozen_at: datetime = Field(default_factory=utc_now)
    as_of: date
    stock_weights: dict[str, float]
    proxy_weights: dict[str, float]
    cash_weight: float = Field(ge=0, le=1)
    metrics: PortfolioMetrics
    fit_window: DateWindow
    monitor_start: date
    residual_threshold: float = Field(default=0.01, gt=0)
    cumulative_threshold: float = Field(default=0.03, gt=0)
    status: Literal["frozen", "retired"] = "frozen"


class DailyMonitorMetrics(ContractModel):
    monitor_id: str = Field(default_factory=lambda: new_id("MON"))
    version_id: str
    monitor_date: date
    previous_date: date
    fund_return: float
    shadow_return: float
    residual: float
    cumulative_residual: float
    contributions: dict[str, float] = Field(default_factory=dict)
    fund_nav: float = Field(gt=0)
    previous_fund_nav: float = Field(gt=0)
    shadow_nav: float = Field(gt=0)
    previous_shadow_nav: float = Field(gt=0)
    data_quality_ok: bool
    alert_level: Literal["normal", "watch", "escalate", "block_alert"]
    evidence_refs: list[str] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=utc_now)


class RunAuditLog(ContractModel):
    audit_id: str = Field(default_factory=lambda: new_id("AUD"))
    run_id: str
    agent: str
    stage: str
    attempt: int = Field(ge=0)
    raw_output: str = ""
    parsed_result: dict[str, Any] | None = None
    repair_count: int = Field(default=0, ge=0, le=2)
    validation_errors: list[str] = Field(default_factory=list)
    status: Literal["ok", "retrying", "blocked", "failed"]
    started_at: datetime = Field(default_factory=utc_now)
    finished_at: datetime = Field(default_factory=utc_now)


class ResearchRun(ContractModel):
    run_id: str = Field(default_factory=lambda: new_id("RUN"))
    request: TaskRequest
    status: RunStatus = "created"
    current_stage: str = "intake"
    task_brief: TaskBrief | None = None
    scorecard: Scorecard | None = None
    parsed_intent: ParsedIntent | None = None
    snapshot_id: str | None = None
    selected_candidate_id: str | None = None
    version_id: str | None = None
    error: str | None = None
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class WorkflowEvent(ContractModel):
    event_id: str = Field(default_factory=lambda: new_id("EVT"))
    run_id: str
    stage: str
    status: str
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)


class LedgerEntry(ContractModel):
    entry_id: str = Field(default_factory=lambda: new_id("LED"))
    version_id: str
    entry_type: Literal["freeze", "initial_capital", "valuation", "monitor_alert"]
    amount: float | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)


class ReportArtifact(ContractModel):
    report_id: str = Field(default_factory=lambda: new_id("RPT"))
    run_id: str
    report_type: Literal[
        "full_report", "short_report", "daily_brief", "advice_report"
    ]
    title: str
    markdown: str
    path: str
    attachments: list[str] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=utc_now)


class AgentEnvelope(ContractModel):
    model_config = ConfigDict(extra="forbid")
    agent: str
    stage: str
    status: AgentStatus
    summary: str
    evidence_refs: list[str] = Field(default_factory=list)
    blockers: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)


class ResearchDirectorOutput(AgentEnvelope):
    task_brief: TaskBrief | None = None
    scorecard: Scorecard | None = None
    parsed_intent: ParsedIntent | None = None
    discussion_questions: list[str] = Field(default_factory=list)
    decision: DirectorDecision | None = None
    monitor_review: DirectorMonitorReview | None = None
    next_actions: list[str] = Field(default_factory=list)


class DataResearcherOutput(AgentEnvelope):
    data_snapshot_id: str | None = None
    disclosure: dict[str, Any] = Field(default_factory=dict)
    market_data: dict[str, Any] = Field(default_factory=dict)
    fund_profile: dict[str, Any] = Field(default_factory=dict)
    holdings_snapshot: dict[str, Any] = Field(default_factory=dict)
    industry_allocation_summary: list[dict[str, Any]] = Field(default_factory=list)
    bond_holdings_summary: dict[str, Any] = Field(default_factory=dict)
    asset_allocation_summary: list[dict[str, Any]] = Field(default_factory=list)
    benchmark_index: dict[str, Any] = Field(default_factory=dict)
    data_request_results: list[dict[str, Any]] = Field(default_factory=list)
    simulation_rules: list[str] = Field(default_factory=list)
    simulation_constraints: dict[str, Any] = Field(default_factory=dict)
    quality_checks: list[QualityCheck] = Field(default_factory=list)
    eligible: bool = False
    handoff: dict[str, list[str]] = Field(default_factory=dict)


class PortfolioResearcherOutput(AgentEnvelope):
    proposals: list[PortfolioCandidate] = Field(default_factory=list)
    critiques: list[Critique] = Field(default_factory=list)
    vote: Vote | None = None
    changed_from_previous: str = ""
    anchor_assessment: AnchorAssessment | None = None


class RiskResearcherOutput(AgentEnvelope):
    candidate_reviews: list[CandidateRiskReview] = Field(default_factory=list)
    overall_verdict: Literal["approve", "approve_with_conditions", "reject"] | None = None
    monitor_assessment: MonitorAssessment | None = None
    conditions: list[str] = Field(default_factory=list)
    ask: list[DataRequest] = Field(default_factory=list)

    def to_review(self, run_id: str) -> RiskReview:
        if self.stage not in ("pre_selection", "monitor_review"):
            raise ValueError("风控阶段无效")
        return RiskReview(
            run_id=run_id,
            stage=self.stage,
            candidate_reviews=self.candidate_reviews,
            overall_verdict=self.overall_verdict,
            monitor_assessment=self.monitor_assessment,
            conditions=self.conditions,
            evidence_refs=self.evidence_refs,
            blockers=self.blockers,
            limitations=self.limitations,
        )


class ReportCitation(ContractModel):
    claim: str
    evidence_refs: list[str] = Field(default_factory=list)


class ReportEditorOutput(AgentEnvelope):
    report_type: Literal[
        "full_report", "short_report", "daily_brief", "advice_report"
    ]
    title: str
    executive_summary: str
    markdown: str
    citations: list[ReportCitation] = Field(default_factory=list)
    missing_information: list[str] = Field(default_factory=list)
    chart_notes: str = ""


class QuantResearchResearcherOutput(AgentEnvelope):
    proposals: list[PortfolioCandidate] = Field(default_factory=list)
    ranking: list[str] = Field(default_factory=list)
    factor_analysis: dict[str, Any] = Field(default_factory=dict)
    selection_plan: StockSelectionPlan | None = None
    ask: list[DataRequest] = Field(default_factory=list)
