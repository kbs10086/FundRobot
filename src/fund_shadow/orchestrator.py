from __future__ import annotations

import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel

from fund_shadow.candidate_tools import (
    build_candidate_tool_result,
    constraint_violations,
)
from fund_shadow.factor_tools import build_factor_research_tool_result
from fund_shadow.risk_tools import analyze_risk
from fund_shadow.interfaces import (
    JsonLLMClient,
    MarketDataProvider,
    QuantEngine,
    ReportWriter,
    VirtualLedger,
)
from fund_shadow.llm import BranchBlockedError
from fund_shadow.prompting import PromptRepository
from fund_shadow.simulation_tools import (
    anchor_candidate,
    build_anchor_tool_result,
    build_intent_tool_result,
    build_r2_tool_result,
    build_r3_tool_result,
    evaluate_candidate as evaluate_simulation_candidate,
)
from fund_shadow.schemas import (
    DailyMonitorMetrics,
    DataRequest,
    DataResearcherOutput,
    DirectorDecision,
    PortfolioCandidate,
    PortfolioMetrics,
    PortfolioResearcherOutput,
    PortfolioVersion,
    QuantResearchResearcherOutput,
    ParsedIntent,
    ReportEditorOutput,
    ResearchDirectorOutput,
    ResearchRun,
    RiskResearcherOutput,
    RiskReview,
    RunAuditLog,
    ScreeningCondition,
    Snapshot,
    StockSelectionPlan,
    TaskBrief,
    TaskRequest,
    WorkflowEvent,
    utc_now,
)
from fund_shadow.stock_selection import (
    build_stock_selection_plan,
    parse_intent_heuristic,
)
from fund_shadow.visualization import build_advice_visualization
from fund_shadow.storage import SQLiteStore


OutputT = TypeVar("OutputT", bound=BaseModel)
RESEARCHERS = (
    "portfolio_researcher_1",
    "portfolio_researcher_2",
    "portfolio_researcher_3",
)


class StageBlocked(RuntimeError):
    """角色状态或硬性流程条件要求显式阻断当前运行。"""


class WorkflowEngine:
    def __init__(
        self,
        store: SQLiteStore,
        llm: JsonLLMClient,
        data_provider: MarketDataProvider,
        quant_engine: QuantEngine,
        ledger: VirtualLedger,
        report_writer: ReportWriter,
        prompt_root: Path = Path("prompts/mvp"),
        *,
        anchor_daily_mse_threshold: float = 2e-5,
        anchor_total_return_gap_threshold: float = 0.02,
        simulation_daily_mse_threshold: float = 8e-5,
        simulation_max_stock_weight: float = 0.2,
    ) -> None:
        self.store = store
        self.llm = llm
        self.data_provider = data_provider
        self.quant_engine = quant_engine
        self.ledger = ledger
        self.report_writer = report_writer
        self.prompts = PromptRepository(prompt_root)
        self.report_dir = Path("var/reports")
        self._audit_lock = threading.RLock()
        if anchor_daily_mse_threshold <= 0:
            raise ValueError("anchor_daily_mse_threshold 必须大于 0")
        if anchor_total_return_gap_threshold <= 0:
            raise ValueError("anchor_total_return_gap_threshold 必须大于 0")
        if simulation_daily_mse_threshold <= 0:
            raise ValueError("simulation_daily_mse_threshold 必须大于 0")
        if not 0 < simulation_max_stock_weight <= 1:
            raise ValueError("simulation_max_stock_weight 必须位于 (0, 1]")
        self.anchor_daily_mse_threshold = float(anchor_daily_mse_threshold)
        self.anchor_total_return_gap_threshold = float(anchor_total_return_gap_threshold)
        self.simulation_daily_mse_threshold = float(simulation_daily_mse_threshold)
        self.simulation_max_stock_weight = float(simulation_max_stock_weight)

    def run_research(self, request: TaskRequest, run_id: str | None = None) -> ResearchRun:
        if run_id is not None:
            try:
                existing = self.store.get_run(run_id)
            except KeyError:
                existing = None
            if existing is not None:
                return self.resume_research(run_id)
        run = ResearchRun(request=request, status="running")
        if run_id is not None:
            run.run_id = run_id
        self.store.create_run(run)
        self.store.append_event(
            WorkflowEvent(run_id=run.run_id, stage="intake", status="created")
        )
        return self._execute_research(run)

    def resume_research(self, run_id: str) -> ResearchRun:
        run = self.store.get_run(run_id)
        if run.status == "completed":
            return run
        run.status = "running"
        run.error = None
        self.store.save_run(run)
        self.store.append_event(
            WorkflowEvent(run_id=run.run_id, stage=run.current_stage, status="resuming")
        )
        return self._execute_research(run)

    def _execute_research(self, run: ResearchRun) -> ResearchRun:
        try:
            intake = self._ensure_intake(run)
            self._apply_parsed_intent(run, intake)
            snapshot, data_output = self._ensure_snapshot(run, intake)
            if run.request.task_mode == "fund_shadow":
                completion_stage = self._execute_fund_simulation(
                    run, snapshot, data_output
                )
            else:
                completion_stage = self._execute_autonomous_advice(
                    run, snapshot, data_output
                )
            run.status = "completed"
            run.current_stage = completion_stage
            run.error = None
            self.store.save_run(run)
            self.store.append_event(
                WorkflowEvent(
                    run_id=run.run_id,
                    stage=completion_stage,
                    status="completed",
                    payload={"version_id": run.version_id},
                )
            )
        except StageBlocked as exc:
            run.status = "blocked"
            run.error = str(exc)
            self.store.save_run(run)
            self.store.append_event(
                WorkflowEvent(
                    run_id=run.run_id,
                    stage=run.current_stage,
                    status="blocked",
                    payload={"error": str(exc)},
                )
            )
        except Exception as exc:
            run.status = "failed"
            run.error = f"{exc.__class__.__name__}: {exc}"
            self.store.save_run(run)
            self.store.append_event(
                WorkflowEvent(
                    run_id=run.run_id,
                    stage=run.current_stage,
                    status="failed",
                    payload={"error": run.error},
                )
            )
        return self.store.get_run(run.run_id)

    def _apply_parsed_intent(
        self,
        run: ResearchRun,
        intake: ResearchDirectorOutput,
    ) -> None:
        """把研究总监解析的自然语言需求合并进结构化请求。"""

        parsed = intake.parsed_intent
        if run.request.task_mode != "portfolio_build":
            if parsed is not None:
                run.parsed_intent = parsed
                self.store.save_run(run)
            return
        if not run.request.user_request_text:
            # 兼容旧结构化入口（--universe/--strategy-template 等）。
            # 没有原文时由结构化请求合成 ParsedIntent，保证量化分支仍能读到
            # 选股方式、范围、资金和参考基金，而不是退化成无特征的默认组合。
            if parsed is None:
                parsed = self._parsed_intent_from_request(run.request)
            run.parsed_intent = parsed
            self.store.save_run(run)
            return
        heuristic = parse_intent_heuristic(
            run.request.user_request_text,
            default_as_of=run.request.as_of,
        )
        if parsed is None or not (parsed.summary or parsed.core_conditions):
            parsed = heuristic
            self.store.append_event(
                WorkflowEvent(
                    run_id=run.run_id,
                    stage="intake",
                    status="intent_fallback",
                    payload={
                        "reason": "研究总监未返回 parsed_intent，运行时使用确定性兜底解析",
                    },
                )
            )
        else:
            # 研究总监偶尔只返回摘要或部分字段；对明确写在原文中的资本、股票池、
            # 参考基金、行业和数量约束用确定性规则补齐，避免下游凭空丢失条件。
            heuristic_constraints = dict(heuristic.constraints or {})
            parsed_constraints = dict(parsed.constraints or {})
            conflicts: dict[str, Any] = {}
            for key, heuristic_value in heuristic_constraints.items():
                if (
                    key in parsed_constraints
                    and parsed_constraints[key] != heuristic_value
                ):
                    conflicts[key] = {
                        "director": parsed_constraints[key],
                        "text": heuristic_value,
                    }
            merged_constraints = {
                **parsed_constraints,
                # 原文里明确写出的硬约束优先于模型推断，避免 LLM 放宽或覆盖用户要求。
                **heuristic_constraints,
            }
            updates: dict[str, Any] = {}
            if not parsed.summary:
                updates["summary"] = heuristic.summary
            if not parsed.raw_text:
                updates["raw_text"] = run.request.user_request_text
            heuristic_reference = heuristic.reference_fund_code
            if (
                heuristic_reference
                and parsed.reference_fund_code
                and heuristic_reference != parsed.reference_fund_code
            ):
                conflicts["reference_fund_code"] = {
                    "director": parsed.reference_fund_code,
                    "text": heuristic_reference,
                }
            reference_code = (
                heuristic_reference
                if heuristic_reference and not merged_constraints.get("no_reference_fund")
                else parsed.reference_fund_code
            )
            if reference_code and merged_constraints.get("no_reference_fund"):
                reference_code = None
            if reference_code != parsed.reference_fund_code:
                updates["reference_fund_code"] = reference_code
            heuristic_universe = [
                code
                for code in heuristic.universe or []
                if code != reference_code
            ]
            if heuristic_universe:
                if list(dict.fromkeys(parsed.universe or [])) != heuristic_universe:
                    conflicts["universe"] = {
                        "director": list(parsed.universe or []),
                        "text": heuristic_universe,
                    }
                updates["universe"] = heuristic_universe
            if heuristic.available_capital is not None:
                if (
                    parsed.available_capital is not None
                    and parsed.available_capital != heuristic.available_capital
                ):
                    conflicts["available_capital"] = {
                        "director": parsed.available_capital,
                        "text": heuristic.available_capital,
                    }
                updates["available_capital"] = heuristic.available_capital
            if heuristic.as_of is not None:
                if parsed.as_of is not None and parsed.as_of != heuristic.as_of:
                    conflicts["as_of"] = {
                        "director": parsed.as_of.isoformat(),
                        "text": heuristic.as_of.isoformat(),
                    }
                updates["as_of"] = heuristic.as_of
            for field in (
                "investment_scope",
                "selection_method",
                "volatility_tolerance",
                "investment_notes",
            ):
                if getattr(parsed, field) in (None, ""):
                    value = getattr(heuristic, field)
                    if value not in (None, ""):
                        updates[field] = value
            if not parsed.core_conditions and heuristic.core_conditions:
                updates["core_conditions"] = list(heuristic.core_conditions)
            else:
                merged_conditions = list(
                    dict.fromkeys(
                        [
                            *(parsed.core_conditions or []),
                            *(heuristic.core_conditions or []),
                        ]
                    )
                )
                if merged_conditions != list(parsed.core_conditions or []):
                    updates["core_conditions"] = merged_conditions
            merged_ambiguities = list(
                dict.fromkeys(
                    [
                        *(parsed.ambiguities or []),
                        *(heuristic.ambiguities or []),
                        *[
                            f"研究总监解析与原文确定性解析在 {key} 上不一致，"
                            f"运行时采用原文解析值 {values['text']}。"
                            for key, values in conflicts.items()
                        ],
                    ]
                )
            )
            if merged_ambiguities != list(parsed.ambiguities or []):
                updates["ambiguities"] = merged_ambiguities
            merged_assumptions = list(
                dict.fromkeys(
                    [
                        *(parsed.assumptions or []),
                        *(heuristic.assumptions or []),
                    ]
                )
            )
            if merged_assumptions != list(parsed.assumptions or []):
                updates["assumptions"] = merged_assumptions
            if merged_constraints != parsed_constraints:
                updates["constraints"] = merged_constraints
            if updates:
                parsed = parsed.model_copy(update=updates)
                self.store.append_event(
                    WorkflowEvent(
                        run_id=run.run_id,
                        stage="intake",
                        status="intent_enriched",
                        payload={
                            "filled_fields": sorted(updates),
                            "conflicts": conflicts,
                            "reason": "使用原文确定性解析补全研究总监缺失的意图字段",
                        },
                    )
                )
        if parsed.task_mode != "portfolio_build":
            parsed = parsed.model_copy(update={"task_mode": "portfolio_build"})
        request = run.request.model_copy(deep=True)
        constraints = dict(parsed.constraints or {})
        if parsed.reference_fund_code and not constraints.get("no_reference_fund"):
            request.reference_fund_code = parsed.reference_fund_code
        if parsed.universe and not request.universe:
            request.universe = [
                item
                for item in dict.fromkeys(parsed.universe)
                if isinstance(item, str) and item.strip()
            ]
        if parsed.investment_scope and not request.investment_scope:
            request.investment_scope = parsed.investment_scope
        if parsed.selection_method and not request.strategy_template:
            request.strategy_template = parsed.selection_method
        if parsed.available_capital is not None and request.available_capital is None:
            request.available_capital = parsed.available_capital
            if request.initial_capital == 1_000_000:
                request.initial_capital = parsed.available_capital
        if parsed.volatility_tolerance and not request.volatility_tolerance:
            request.volatility_tolerance = parsed.volatility_tolerance
        if parsed.investment_notes and not request.investment_notes:
            request.investment_notes = parsed.investment_notes
        try:
            parsed_weight_cap = float(constraints.get("max_stock_weight"))
            if 0 < parsed_weight_cap <= 1:
                request.max_stock_weight = parsed_weight_cap
        except (TypeError, ValueError):
            pass
        if parsed.as_of is not None and request.as_of == date.today():
            shift = parsed.as_of - request.as_of
            if shift:
                request.as_of = parsed.as_of
                request.fit_window = request.fit_window.model_copy(
                    update={
                        "start": request.fit_window.start + shift,
                        "end": request.fit_window.end + shift,
                    }
                )
                if request.validation_window is not None:
                    request.validation_window = request.validation_window.model_copy(
                        update={
                            "start": request.validation_window.start + shift,
                            "end": request.validation_window.end + shift,
                        }
                    )
                if request.monitor_start is not None:
                    request.monitor_start = request.monitor_start + shift
        run.request = request
        run.parsed_intent = parsed
        self.store.save_run(run)

    @staticmethod
    def _parsed_intent_from_request(request: TaskRequest) -> ParsedIntent:
        parts: list[str] = []
        conditions: list[str] = []
        if request.reference_fund_code:
            parts.append(f"模仿公募基金 {request.reference_fund_code}")
            conditions.append(f"参考基金：{request.reference_fund_code}")
        if request.investment_scope:
            parts.append(f"投资范围倾向 {request.investment_scope}")
            conditions.append(f"投资范围：{request.investment_scope}")
        if request.strategy_template:
            parts.append(f"选股方式为 {request.strategy_template}")
            conditions.append(f"选股方式：{request.strategy_template}")
        if request.available_capital is not None:
            parts.append(f"可用资金 {request.available_capital:.0f} 元")
            conditions.append(f"可用资金：{request.available_capital:.0f} 元")
        if request.volatility_tolerance:
            parts.append(f"可接受波动 {request.volatility_tolerance}")
            conditions.append(f"波动容忍：{request.volatility_tolerance}")
        if request.universe:
            conditions.append(f"显式股票池：{len(request.universe)} 只")
        if request.investment_notes:
            conditions.append(f"其他要求：{request.investment_notes}")
        if not parts:
            parts.append("按结构化请求和运行时默认约束构建研究性组合")
        return ParsedIntent(
            raw_text="",
            summary="；".join(parts) + "。",
            task_mode=request.task_mode,
            reference_fund_code=request.reference_fund_code,
            universe=list(request.universe),
            investment_scope=request.investment_scope,
            selection_method=request.strategy_template,
            available_capital=request.available_capital,
            volatility_tolerance=request.volatility_tolerance,
            investment_notes=request.investment_notes,
            as_of=request.as_of,
            core_conditions=conditions,
            constraints={"max_stock_weight": request.max_stock_weight},
            ambiguities=["本次使用结构化参数，未提供自然语言原文；条件解释以请求字段为准。"],
            assumptions=[
                "所有筛选和因子计算只使用 as_of 前可得数据。",
                "未提供可用资金时默认最多 8 只，任何情况下不超过 30 只。",
            ],
        )

    # ------------------------------------------------------------------
    # 基金持仓模拟工作流
    # ------------------------------------------------------------------
    def _execute_fund_simulation(
        self,
        run: ResearchRun,
        snapshot: Snapshot,
        data_output: DataResearcherOutput,
    ) -> str:
        anchor_output, anchor, anchor_tool = self._ensure_anchor_check(
            run, snapshot, data_output
        )
        if bool(anchor_tool.get("within_threshold")):
            version = self._ensure_freeze_candidate(run, snapshot, anchor)
            self._ensure_short_report(
                run,
                snapshot,
                data_output,
                anchor_output,
                anchor,
                anchor_tool,
                version,
            )
            return "short_report"

        r2_output, r2_candidates = self._ensure_r2_simulation(
            run, snapshot, data_output, anchor, anchor_tool
        )
        r3_output, r3_candidates = self._ensure_r3_simulation(
            run, snapshot, data_output, anchor, anchor_tool
        )
        candidates = [anchor, *r2_candidates, *r3_candidates]
        ids = [item.candidate_id for item in candidates]
        if len(ids) != len(set(ids)):
            raise StageBlocked("模拟候选 ID 存在重复")
        discussion_outputs, ranking, scores = self._ensure_discussion(
            run,
            snapshot,
            data_output,
            candidates,
            anchor,
            anchor_tool,
        )
        risk = self._ensure_simulation_risk(
            run,
            snapshot,
            data_output,
            candidates,
            anchor,
            anchor_tool,
            discussion_outputs,
        )
        snapshot = self.store.get_snapshot(run.snapshot_id or "")
        selected = self._choose_risk_approved_candidate(candidates, ranking, risk)
        version = self._ensure_freeze_candidate(run, snapshot, selected)
        self._ensure_detailed_report(
            run,
            snapshot,
            data_output,
            anchor_output,
            anchor,
            anchor_tool,
            candidates,
            discussion_outputs,
            ranking,
            scores,
            risk,
            selected,
            version,
        )
        return "full_report"

    def _ensure_anchor_check(
        self,
        run: ResearchRun,
        snapshot: Snapshot,
        data_output: DataResearcherOutput,
    ) -> tuple[PortfolioResearcherOutput, PortfolioCandidate, dict[str, Any]]:
        thresholds = self._effective_thresholds(data_output)
        output = self._audit_output(
            run.run_id,
            "portfolio_researcher_1",
            "anchor_check",
            PortfolioResearcherOutput,
        )
        tool_result = build_anchor_tool_result(
            snapshot,
            self.quant_engine,
            daily_mse_threshold=thresholds["anchor_daily_mse_threshold"],
            total_return_gap_threshold=thresholds[
                "anchor_total_return_gap_threshold"
            ],
        )
        if not tool_result.get("ok"):
            raise StageBlocked(
                "研究员1锚定组合构建/评估失败："
                + str(tool_result.get("error") or "未返回可用结果")
            )
        anchor = PortfolioCandidate.model_validate(tool_result["anchor_candidate"])
        anchor.run_id = run.run_id
        anchor.owner = "portfolio_researcher_1"
        try:
            anchor = evaluate_simulation_candidate(
                snapshot,
                anchor,
                self.quant_engine,
                allowed_universe={item.symbol for item in snapshot.holdings},
            )
        except Exception as exc:
            raise StageBlocked(f"研究员1锚定组合校验失败：{exc}") from exc
        assert anchor.metrics is not None
        daily_mse = anchor.metrics.daily_mse
        total_gap = anchor.metrics.total_return_gap
        within_threshold = bool(
            daily_mse is not None
            and total_gap is not None
            and daily_mse <= thresholds["anchor_daily_mse_threshold"]
            and abs(total_gap) <= thresholds["anchor_total_return_gap_threshold"]
        )
        tool_result["anchor_candidate"] = anchor.model_dump(mode="json")
        tool_result["anchor_metrics"] = anchor.metrics.model_dump(mode="json")
        tool_result["within_threshold"] = within_threshold
        self.store.save_candidate(run.run_id, anchor)
        if output is None:
            self._begin(run, "anchor_check")
            output = self._call(
                run=run,
                agent="portfolio_researcher_1",
                stage="anchor_check",
                output_model=PortfolioResearcherOutput,
                sections={
                    "TOOL_RESULTS": tool_result,
                    "DATA_RESEARCHER_OUTPUT": data_output,
                    "DATA_SNAPSHOT": self._portfolio_snapshot_summary(snapshot),
                    "REQUEST": run.request,
                    "EVALUATION_RULES": {
                        "daily_mse_threshold": thresholds["anchor_daily_mse_threshold"],
                        "abs_total_return_gap_threshold": thresholds[
                            "anchor_total_return_gap_threshold"
                        ],
                        "rule": (
                            "within_threshold=true 当且仅当 daily_mse 不超过阈值且 "
                            "|total_return_gap| 不超过阈值；no_major_change 必须与之一致。"
                        ),
                    },
                },
                instruction=(
                    "你是组合模拟研究员1。TOOL_RESULTS.anchor_candidate 是你按照最近一期"
                    "完整披露持仓构建并在沙盒中评估的锚定组合。请核对 daily_mse 和 "
                    "total_return_gap，对照 EVALUATION_RULES 判断是否没有重大调仓，"
                    "在 anchor_assessment 中给出 no_major_change、within_threshold、"
                    "指标数值、阈值和简要理由；proposals 为空，不得提交其他候选。"
                ),
                snapshot_id=snapshot.snapshot_id,
            )
            self._finish(
                run,
                "anchor_check",
                {"within_threshold": within_threshold},
            )
        self._require_ok(output)
        if output.anchor_assessment is None:
            raise StageBlocked("研究员1未在 anchor_assessment 中给出锚定检查结论")
        return output, anchor, tool_result

    def _ensure_r2_simulation(
        self,
        run: ResearchRun,
        snapshot: Snapshot,
        data_output: DataResearcherOutput,
        anchor: PortfolioCandidate | None,
        anchor_tool: dict[str, Any] | None,
        *,
        instruction: str | None = None,
        max_stock_weight_override: float | None = None,
    ) -> tuple[PortfolioResearcherOutput, list[PortfolioCandidate]]:
        max_stock_weight = (
            max_stock_weight_override
            if max_stock_weight_override is not None
            else self._simulation_cap(run, data_output, anchor)
        )
        thresholds = self._effective_thresholds(data_output)
        tool_result = build_r2_tool_result(
            snapshot,
            anchor,
            self.quant_engine,
            max_stock_weight=max_stock_weight,
            daily_mse_threshold=thresholds["simulation_daily_mse_threshold"],
        )
        return self._ensure_simulation_stage(
            run=run,
            snapshot=snapshot,
            data_output=data_output,
            anchor=anchor,
            anchor_tool=anchor_tool,
            agent="portfolio_researcher_2",
            stage="simulation_2",
            tool_result=tool_result,
            allowed_universe=set(anchor.stock_weights),
            max_stock_weight=max_stock_weight,
            instruction=(
                instruction
                or "你是组合模拟研究员2。锚定组合与基金实际收益存在明显差异；"
                "TOOL_RESULTS.candidate_pool 是运行时以完整披露持仓为起点、在最近回看窗口"
                "内最小化日收益 MSE 得到的权重优化候选。请从中选择最贴近基金实际收益且"
                "偏离合理的一个（或按简报要求提交 1–2 个），输出 proposals 并说明选择理由；"
                "不得手工改权重或指标，最终以运行时沙盒结果为准。"
            ),
        )

    def _ensure_r3_simulation(
        self,
        run: ResearchRun,
        snapshot: Snapshot,
        data_output: DataResearcherOutput,
        anchor: PortfolioCandidate,
        anchor_tool: dict[str, Any],
        *,
        universe_override: list[str] | None = None,
        instruction: str | None = None,
        max_stock_weight_override: float | None = None,
    ) -> tuple[PortfolioResearcherOutput, list[PortfolioCandidate]]:
        max_stock_weight = (
            max_stock_weight_override
            if max_stock_weight_override is not None
            else self._simulation_cap(run, data_output, anchor)
        )
        thresholds = self._effective_thresholds(data_output)
        tool_result = build_r3_tool_result(
            snapshot,
            anchor,
            self.quant_engine,
            max_stock_weight=max_stock_weight,
            daily_mse_threshold=thresholds["simulation_daily_mse_threshold"],
            universe=universe_override,
        )
        return self._ensure_simulation_stage(
            run=run,
            snapshot=snapshot,
            data_output=data_output,
            anchor=anchor,
            anchor_tool=anchor_tool,
            agent="portfolio_researcher_3",
            stage="simulation_3",
            tool_result=tool_result,
            allowed_universe=set(universe_override or anchor.stock_weights),
            max_stock_weight=max_stock_weight,
            instruction=(
                instruction
                or "你是组合模拟研究员3。TOOL_RESULTS.candidate_pool 是按基金公开行业配置"
                "为目标、以完整披露持仓股票为可选池构造的行业贴合候选。请结合"
                "DATA_RESEARCHER_OUTPUT 中的投资策略、行业配置和硬性规则，比较各候选的"
                "日收益 MSE 与总收益差，从中挑选与基金实际收益最接近的一个输出为"
                "proposals；不得手工改权重或指标。"
            ),
        )

    def _execute_autonomous_advice(
        self,
        run: ResearchRun,
        snapshot: Snapshot,
        data_output: DataResearcherOutput,
    ) -> str:
        if snapshot.reference_fund_code:
            return self._execute_reference_advice(run, snapshot, data_output)
        return self._execute_quant_advice(run, snapshot, data_output)

    def _execute_intent_advice(
        self,
        run: ResearchRun,
        snapshot: Snapshot,
        data_output: DataResearcherOutput,
    ) -> str:
        output, candidates, tool_result = self._ensure_intent_r3(
            run, snapshot, data_output
        )
        if not candidates:
            raise StageBlocked("研究员3未选择任何自主策略候选")
        ranking = [item.candidate_id for item in candidates]
        risk = self._ensure_advice_risk(
            run,
            snapshot,
            data_output,
            candidates,
            None,
            None,
            [],
            mode="intent",
            intent_tool_result=tool_result,
        )
        selected = self._choose_risk_approved_candidate(
            candidates, ranking, risk
        )
        version = self._ensure_freeze_candidate(run, snapshot, selected)
        self._ensure_advice_report(
            run,
            snapshot,
            data_output,
            candidates,
            ranking,
            {},
            risk,
            selected,
            version,
            mode="intent",
            discussion_outputs=[],
            intent_tool_result=tool_result,
            r3_output=output,
        )
        return "advice_report"

    # ------------------------------------------------------------------
    # 2.0：无参考基金 -> quant_research_researcher
    # ------------------------------------------------------------------
    def _execute_quant_advice(
        self,
        run: ResearchRun,
        snapshot: Snapshot,
        data_output: DataResearcherOutput,
    ) -> str:
        plan, snapshot = self._ensure_stock_selection_plan(
            run, snapshot, data_output
        )
        output, candidates, ranking, tool_result, snapshot = (
            self._ensure_factor_research(
                run, snapshot, data_output, plan
            )
        )
        if not candidates:
            raise StageBlocked("量化研究研究员未选择任何因子组合候选")
        risk = self._ensure_advice_risk(
            run,
            snapshot,
            data_output,
            candidates,
            None,
            None,
            [],
            mode="quant",
            intent_tool_result=tool_result,
        )
        selected = self._choose_risk_approved_candidate(
            candidates, ranking, risk
        )
        snapshot = self.store.get_snapshot(run.snapshot_id or "")
        version = self._ensure_freeze_candidate(run, snapshot, selected)
        self._ensure_advice_report(
            run,
            snapshot,
            data_output,
            candidates,
            ranking,
            {},
            risk,
            selected,
            version,
            mode="quant",
            discussion_outputs=[],
            intent_tool_result=tool_result,
            quant_output=output,
        )
        return "advice_report"

    def _ensure_stock_selection_plan(
        self,
        run: ResearchRun,
        snapshot: Snapshot,
        data_output: DataResearcherOutput,
    ) -> tuple[StockSelectionPlan, Snapshot]:
        ask_history: list[dict[str, Any]] = []
        output: QuantResearchResearcherOutput | None = None
        for ask_round in range(3):
            baseline = build_stock_selection_plan(
                run.parsed_intent,
                snapshot,
                run.request,
            )
            output = self._audit_output(
                run.run_id,
                "quant_research_researcher",
                "stock_selection",
                QuantResearchResearcherOutput,
            )
            if output is not None and output.selection_plan is None:
                output = None
            if output is None:
                self._begin(run, "stock_selection")
                sections: dict[str, Any] = {
                    "PARSED_INTENT": run.parsed_intent,
                    "REQUEST": run.request,
                    "DATA_RESEARCHER_OUTPUT": data_output,
                    "DATA_SNAPSHOT": self._portfolio_snapshot_summary(snapshot),
                    "SELECTION_BASELINE": baseline,
                    "AVAILABLE_FIELDS": baseline.available_fields,
                    "SKILL": "stock-selection 与 factor 技能已加载在系统提示中。",
                }
                if ask_history:
                    sections["ASK_RESULTS"] = ask_history
                output = self._call(
                    run=run,
                    agent="quant_research_researcher",
                    stage="stock_selection",
                    output_model=QuantResearchResearcherOutput,
                    sections=sections,
                    instruction=(
                        "你是量化研究研究员。请按 stock-selection 技能，把用户意图转为"
                        "可执行筛选条件并输出 selection_plan。候选股票池只能来自 DATA_SNAPSHOT；"
                        "无法执行的条件必须标 executable=false 并写入 data_limitations；"
                        "处理行业/主题歧义，不得编造股票、财务或估值数据。本阶段 proposals 为空。"
                        "只有补充指定数据才能把用户明确要求转为条件时，才输出"
                        " status=needs_more_data 和具体 ask；否则直接给出计划并记录限制。"
                    ),
                    snapshot_id=snapshot.snapshot_id,
                )
                self._finish(
                    run,
                    "stock_selection",
                    {"snapshot_id": snapshot.snapshot_id},
                )
            if output.status == "needs_more_data":
                if not output.ask:
                    raise StageBlocked("量化研究研究员在选股计划阶段请求数据但未提供具体 ask")
                if ask_round >= 2:
                    raise StageBlocked("选股计划阶段在三次数据请求后仍无法完成")
                snapshot, results, _ = self._process_data_requests(
                    run,
                    snapshot,
                    output.ask,
                    "stock_selection",
                )
                ask_history.extend(results)
                output = None
                baseline = build_stock_selection_plan(
                    run.parsed_intent,
                    snapshot,
                    run.request,
                )
                continue
            self._require_ok(output)
            break
        if output is None:
            raise StageBlocked("量化研究研究员在数据请求后未返回选股计划")
        self._require_ok(output)
        plan = output.selection_plan
        if plan is None:
            plan = baseline
            self.store.append_event(
                WorkflowEvent(
                    run_id=run.run_id,
                    stage="stock_selection",
                    status="plan_fallback",
                    payload={"reason": "量化研究研究员未返回 selection_plan，使用确定性规则计划"},
                )
            )
        return self._normalize_selection_plan(plan, baseline, snapshot), snapshot

    @staticmethod
    def _normalize_selection_plan(
        plan: StockSelectionPlan,
        baseline: StockSelectionPlan,
        snapshot: Snapshot,
    ) -> StockSelectionPlan:
        prices = {bar.symbol for bar in snapshot.stock_prices}
        valid = [
            symbol
            for symbol in dict.fromkeys(snapshot.user_universe)
            if symbol in prices
        ]
        universe = [
            symbol for symbol in plan.candidate_universe if symbol in set(valid)
        ]
        if not universe:
            universe = list(baseline.candidate_universe) or valid
        conditions = list(plan.conditions)
        symbol_conditions = [
            index
            for index, condition in enumerate(conditions)
            if condition.field == "symbol" and condition.operator == "in"
        ]
        if symbol_conditions:
            for index in symbol_conditions:
                conditions[index] = conditions[index].model_copy(
                    update={"value": universe, "executable": True}
                )
        else:
            conditions.insert(
                0,
                baseline.conditions[0].model_copy(update={"value": universe})
                if baseline.conditions
                else ScreeningCondition(
                    field="symbol",
                    operator="in",
                    value=universe,
                    executable=True,
                    rationale="仅使用运行时快照中已有行情的股票池。",
                ),
            )

        def unique(items: list[str]) -> list[str]:
            return list(dict.fromkeys(item for item in items if item))

        # 用户已明确的持有数量和单票上限以确定性基线为准，LLM 的计划只能细化，
        # 不能放宽或覆盖任务约束。
        target_count = baseline.target_holding_count or plan.target_holding_count
        if target_count is not None:
            target_count = max(1, min(30, int(target_count)))
        max_weight = baseline.max_stock_weight or plan.max_stock_weight
        return plan.model_copy(
            update={
                "intent_summary": plan.intent_summary or baseline.intent_summary,
                "candidate_universe": universe,
                "conditions": conditions,
                "target_holding_count": target_count,
                "max_stock_weight": max_weight,
                "available_fields": unique(
                    [*plan.available_fields, *baseline.available_fields]
                ),
                "ambiguities": unique(
                    [*plan.ambiguities, *baseline.ambiguities]
                ),
                "data_limitations": unique(
                    [*plan.data_limitations, *baseline.data_limitations]
                ),
                "fallback_actions": unique(
                    [*plan.fallback_actions, *baseline.fallback_actions]
                ),
            }
        )

    def _merge_plan_after_ask(
        self,
        run: ResearchRun,
        plan: StockSelectionPlan,
        snapshot: Snapshot,
        *,
        include_new_symbols: bool,
    ) -> StockSelectionPlan:
        """ask 获得新数据后重新评估筛选条件的可执行性。

        保留量化角色给出的自定义条件，但当新快照已经能执行某个条件时，
        用确定性 baseline 的条件替换/追加，避免 ST、行业、估值等条件在
        factor_research 阶段 ask 成功后仍被当作不可执行而放行。
        """

        baseline = build_stock_selection_plan(
            run.parsed_intent,
            snapshot,
            run.request,
        )
        available = set(baseline.available_fields)
        baseline_by_key = {
            (condition.field, condition.operator): condition
            for condition in baseline.conditions
            if condition.executable
        }
        merged: list[ScreeningCondition] = []
        seen: set[tuple[str, str]] = set()
        for condition in plan.conditions:
            key = (condition.field, condition.operator)
            if key in seen:
                continue
            if not condition.executable:
                replacement = baseline_by_key.get(key)
                if replacement is not None:
                    merged.append(
                        condition.model_copy(
                            update={
                                "executable": True,
                                "value": replacement.value,
                                "rationale": replacement.rationale,
                            }
                        )
                    )
                    seen.add(key)
                    continue
                if condition.field in {"valuation", "fundamentals"} and condition.field in available:
                    # 数据已经通过 ask 补充，具体阈值条件由 baseline 或角色自定义条件承担。
                    seen.add(key)
                    continue
                if condition.field in available:
                    merged.append(
                        condition.model_copy(
                            update={
                                "executable": True,
                                "rationale": condition.rationale
                                or "通过 ask 补充数据后可执行。",
                            }
                        )
                    )
                    seen.add(key)
                    continue
            merged.append(condition)
            seen.add(key)
        for condition in baseline.conditions:
            key = (condition.field, condition.operator)
            if condition.executable and key not in seen:
                merged.append(condition)
                seen.add(key)
        universe = (
            list(snapshot.user_universe)
            if include_new_symbols and snapshot.user_universe
            else list(plan.candidate_universe)
        )
        updated = plan.model_copy(
            update={
                "conditions": merged,
                "candidate_universe": universe,
            }
        )
        return self._normalize_selection_plan(updated, baseline, snapshot)

    def _ensure_factor_research(
        self,
        run: ResearchRun,
        snapshot: Snapshot,
        data_output: DataResearcherOutput,
        plan: StockSelectionPlan,
    ) -> tuple[
        QuantResearchResearcherOutput,
        list[PortfolioCandidate],
        list[str],
        dict[str, Any],
        Snapshot,
    ]:
        data_cap = self._advice_cap(run, data_output)
        plan_cap = (
            plan.max_stock_weight
            if plan.max_stock_weight is not None
            else data_cap
        )
        # data_researcher 可以收紧硬规则，但不能被选股计划的默认值遮蔽。
        cap = min(plan_cap, data_cap)
        cap = max(0.001, min(1.0, float(cap)))
        ask_history: list[dict[str, Any]] = []
        output: QuantResearchResearcherOutput | None = None
        tool_result: dict[str, Any] = {}
        for ask_round in range(3):
            tool_result = build_factor_research_tool_result(
                snapshot,
                plan,
                intent=run.parsed_intent,
                quant_engine=self.quant_engine,
                max_stock_weight=cap,
            )
            if not tool_result.get("ok"):
                raise StageBlocked(
                    "因子挖掘工具失败："
                    + str(
                        "；".join(tool_result.get("errors") or [])
                        or "没有可用候选"
                    )
                )
            pool = {
                item["candidate_id"]: PortfolioCandidate.model_validate(item)
                for item in tool_result.get("candidate_pool", [])
            }
            if not pool:
                raise StageBlocked("因子挖掘工具未返回候选")
            output = self._audit_output(
                run.run_id,
                "quant_research_researcher",
                "factor_research",
                QuantResearchResearcherOutput,
            )
            if output is not None:
                if not output.proposals or any(
                    item.candidate_id not in pool for item in output.proposals
                ):
                    output = None
            if output is None:
                self._begin(run, "factor_research")
                factor_sections: dict[str, Any] = {
                    "TOOL_RESULTS": tool_result,
                    "PARSED_INTENT": run.parsed_intent,
                    "SELECTION_PLAN": plan,
                    "DATA_RESEARCHER_OUTPUT": data_output,
                    "DATA_SNAPSHOT": self._portfolio_snapshot_summary(snapshot),
                    "REQUEST": run.request,
                }
                if ask_history:
                    factor_sections["ASK_RESULTS"] = ask_history
                output = self._call(
                    run=run,
                    agent="quant_research_researcher",
                    stage="factor_research",
                    output_model=QuantResearchResearcherOutput,
                    sections=factor_sections,
                    instruction=(
                        "你是量化研究研究员。TOOL_RESULTS.candidate_pool 是运行时通过"
                        "因子挖掘生成的候选。请从候选池中选择 1–2 个（按优先顺序）作为 "
                        "proposals，并给出覆盖全部候选的 ranking。不要手改权重或指标。"
                        "如果 TOOL_RESULTS.missing_data 中的数据对用户明确要求或关键风险"
                        "判断是必要的，输出 status=needs_more_data 并填写 ask（具体 dataset、"
                        "symbols、fields、reason）；否则完成选择，并在 limitations 中说明数据限制。"
                    ),
                    snapshot_id=snapshot.snapshot_id,
                )
                self._finish(
                    run,
                    "factor_research",
                    {"candidate_ids": list(pool)},
                )
            if output.status == "needs_more_data":
                if not output.ask:
                    raise StageBlocked("量化研究研究员请求更多数据但未提供具体 ask")
                if ask_round >= 2:
                    raise StageBlocked("量化研究研究员在三次数据请求后仍无法完成")
                snapshot, results, _ = self._process_data_requests(
                    run,
                    snapshot,
                    output.ask,
                    "factor_research",
                )
                ask_history.extend(results)
                if any(item.get("supported") for item in results):
                    plan = self._merge_plan_after_ask(
                        run,
                        plan,
                        snapshot,
                        include_new_symbols=any(
                            item.get("dataset") == "extra_symbols"
                            and item.get("supported")
                            for item in results
                        ),
                    )
                output = None
                continue
            break
        assert output is not None
        self._require_ok(output)
        pool_items = {
            item["candidate_id"]: item
            for item in tool_result.get("candidate_pool", [])
        }
        selected_ids = [
            item.candidate_id
            for item in output.proposals
            if item.candidate_id in pool_items
        ]
        if not selected_ids:
            fallback_id = tool_result.get("recommended_candidate_id")
            if fallback_id in pool_items:
                selected_ids = [fallback_id]
                self.store.append_event(
                    WorkflowEvent(
                        run_id=run.run_id,
                        stage="factor_research",
                        status="proposal_fallback",
                        payload={
                            "reason": "量化角色未选择有效候选，使用工具推荐候选",
                            "candidate_id": fallback_id,
                        },
                    )
                )
            else:
                raise StageBlocked("量化研究研究员未选择有效因子候选")
        proposal_by_id = {
            item.candidate_id: item for item in output.proposals
        }
        candidates: list[PortfolioCandidate] = []
        allowed_universe = set(tool_result.get("filtered_universe") or snapshot.user_universe)
        for candidate_id in selected_ids:
            candidate = PortfolioCandidate.model_validate(pool_items[candidate_id])
            proposal = proposal_by_id.get(candidate_id)
            if proposal is not None:
                if proposal.rationale:
                    candidate.rationale = proposal.rationale
                if proposal.key_risks:
                    candidate.key_risks = list(proposal.key_risks)
                if proposal.assumptions:
                    candidate.assumptions = list(proposal.assumptions)
                candidate.confidence = proposal.confidence
            try:
                candidate = evaluate_simulation_candidate(
                    snapshot,
                    candidate,
                    self.quant_engine,
                    allowed_universe=allowed_universe,
                    max_stock_weight=cap,
                )
            except Exception as exc:
                raise StageBlocked(
                    f"量化候选 {candidate_id} 校验失败：{exc}"
                ) from exc
            candidate.run_id = run.run_id
            candidate.owner = "quant_research_researcher"
            self.store.save_candidate(run.run_id, candidate)
            candidates.append(candidate)

        ranking = [item for item in output.ranking if item in pool_items]
        for candidate_id in pool_items:
            if candidate_id not in ranking:
                ranking.append(candidate_id)
        # 保证角色首选候选排在投票式排序之前，最终仍以风控通过为准。
        ranking = [
            *[item for item in selected_ids if item in ranking],
            *[item for item in ranking if item not in selected_ids],
        ]
        return output, candidates, ranking, tool_result, snapshot

    def _process_data_requests(
        self,
        run: ResearchRun,
        snapshot: Snapshot,
        requests: list[DataRequest],
        requester_stage: str,
    ) -> tuple[Snapshot, list[dict[str, Any]], DataResearcherOutput | None]:
        raw_requests = [
            item.model_dump(mode="json") if isinstance(item, BaseModel) else dict(item)
            for item in requests
        ]
        enrich: dict[str, Any]
        provider_method = getattr(self.data_provider, "enrich_snapshot", None)
        if provider_method is None:
            enrich = {
                "ok": False,
                "results": [
                    {
                        "request": item,
                        "dataset": item.get("dataset"),
                        "supported": False,
                        "symbols": item.get("symbols", []),
                        "fields": item.get("fields", []),
                        "observation_count": 0,
                        "notes": "当前数据提供器不支持 ask 数据请求。",
                        "required": item.get("required", True),
                    }
                    for item in raw_requests
                ],
                "errors": ["当前数据提供器不支持 enrich_snapshot"],
            }
        else:
            try:
                enrich = provider_method(snapshot, raw_requests)
            except Exception as exc:
                enrich = {
                    "ok": False,
                    "results": [],
                    "errors": [f"{type(exc).__name__}: {exc}"],
                }
        results = list(enrich.get("results") or [])
        if not results:
            results = [
                {
                    "request": item,
                    "dataset": item.get("dataset"),
                    "supported": False,
                    "symbols": item.get("symbols", []),
                    "fields": item.get("fields", []),
                    "observation_count": 0,
                    "notes": "；".join(enrich.get("errors") or ["数据请求未返回结果"]),
                    "required": item.get("required", True),
                }
                for item in raw_requests
            ]
        enriched_snapshot = enrich.get("snapshot")
        if isinstance(enriched_snapshot, Snapshot):
            snapshot = enriched_snapshot
        history = list(snapshot.additional_data.get("ask_history") or [])
        history.append(
            {
                "requester_stage": requester_stage,
                "requests": raw_requests,
                "results": results,
                "errors": list(enrich.get("errors") or []),
            }
        )
        additional = dict(snapshot.additional_data)
        additional["ask_history"] = history
        snapshot.additional_data = additional
        snapshot = Snapshot.model_validate(snapshot.model_dump(mode="json"))
        if (
            run.request.task_mode == "portfolio_build"
            and snapshot.user_universe
            and list(run.request.universe) != list(snapshot.user_universe)
        ):
            # extra_symbols 补充后同步请求股票池，恢复旧任务时不会因窗口不一致
            # 重新构建快照而丢掉 ask 已经取得的数据。
            run.request = run.request.model_copy(
                update={"universe": list(snapshot.user_universe)}
            )
        self.store.save_snapshot(run.run_id, snapshot)
        run.snapshot_id = snapshot.snapshot_id
        self.store.save_run(run)
        self._begin(run, "data_request")
        data_output = self._call(
            run=run,
            agent="data_researcher",
            stage="data_request",
            output_model=DataResearcherOutput,
            sections={
                "ASK_REQUEST": raw_requests,
                "ASK_RESULT": {
                    "ok": bool(enrich.get("ok")),
                    "results": results,
                    "errors": list(enrich.get("errors") or []),
                    "summary": enrich.get("summary"),
                },
                "DATA_SNAPSHOT": self._portfolio_snapshot_summary(snapshot),
            },
            instruction=(
                "量化研究研究员或风控研究员通过 ask 请求了补充数据。请审查 ASK_RESULT："
                "只总结工具实际返回的数据；明确 supported/observation_count 和时点限制。"
                "本阶段允许 status=ok 且 eligible=true 表示请求已处理；"
                "如果数据不支持，仍返回 ok 并在 limitations 中清楚说明，由请求角色"
                "根据 ASK_RESULTS 决定是否继续。"
            ),
            snapshot_id=snapshot.snapshot_id,
        )
        self._finish(
            run,
            "data_request",
            {"requester_stage": requester_stage, "request_count": len(raw_requests)},
        )
        return snapshot, results, data_output

    def _execute_reference_advice(
        self,
        run: ResearchRun,
        snapshot: Snapshot,
        data_output: DataResearcherOutput,
    ) -> str:
        anchor, anchor_tool = self._ensure_reference_anchor_baseline(
            run, snapshot, data_output
        )
        reference_label = (
            snapshot.reference_fund_name
            or snapshot.reference_fund_code
            or "参考基金"
        )
        r2_instruction = (
            f"你是组合模拟研究员2。本次是自主策略研究，用户选择模仿参考基金"
            f"「{reference_label}」，不执行研究员1的‘无重大调仓则跳过’分支。"
            "TOOL_RESULTS.candidate_pool 是运行时以参考基金最近一期完整持仓为起点、"
            "在回看窗口内最小化相对参考基金日收益 MSE 的权重优化候选。"
            "请结合 REQUEST 中的用户投资意向，选择与参考基金收益最接近且相对披露"
            "权重偏离可解释的一个候选，说明与用户选股范围/资金/波动容忍的关系；"
            "不得手工改权重或指标。"
        )
        reference_cap = self._reference_advice_cap(run, data_output)
        r2_output, r2_candidates = self._ensure_r2_simulation(
            run,
            snapshot,
            data_output,
            anchor,
            anchor_tool,
            instruction=r2_instruction,
            max_stock_weight_override=reference_cap,
        )
        r3_instruction = (
            f"你是组合模拟研究员3。本次是自主策略研究，用户选择模仿参考基金"
            f"「{reference_label}」，不执行研究员1的‘无重大调仓则跳过’分支。"
            "TOOL_RESULTS.candidate_pool 以参考基金公开行业配置为目标；"
            "若用户提供了选股范围，则以该股票池为可选池，否则以参考基金完整持仓"
            "股票为可选池。请结合投资策略、用户投资意向和候选指标，选择与参考基金"
            "实际收益接近且符合用户要求的一个候选；不得手工改权重或指标。"
        )
        r3_output, r3_candidates = self._ensure_r3_simulation(
            run,
            snapshot,
            data_output,
            anchor,
            anchor_tool,
            universe_override=snapshot.user_universe or None,
            instruction=r3_instruction,
            max_stock_weight_override=reference_cap,
        )
        candidates = [*r2_candidates, *r3_candidates]
        if not candidates:
            raise StageBlocked("研究员2和研究员3均未提交自主策略参考基金候选")
        ids = [item.candidate_id for item in candidates]
        if len(ids) != len(set(ids)):
            raise StageBlocked("自主策略参考基金候选 ID 存在重复")
        discussion_outputs, ranking, scores = self._ensure_discussion(
            run,
            snapshot,
            data_output,
            candidates,
            anchor,
            anchor_tool,
            agents=("portfolio_researcher_2", "portfolio_researcher_3"),
            focus=(
                "比较相对参考基金收益的 MSE、总收益差、与参考基金完整持仓和行业配置"
                "的偏离、投资策略一致性，以及和用户投资意向、可用资金、波动容忍和"
                "选股范围的匹配度；检查风险可解释性。"
            ),
            instruction=(
                "研究员2和3进入讨论选择。请对全部候选给出完整排序，说明每个候选的"
                "主要优点、风险或质疑，并结合用户投资意向与参考基金风格选出最合适的"
                "一个。不得修改候选权重或新增候选，proposals 必须为空。"
            ),
        )
        risk = self._ensure_advice_risk(
            run,
            snapshot,
            data_output,
            candidates,
            anchor,
            anchor_tool,
            discussion_outputs,
            mode="reference",
        )
        snapshot = self.store.get_snapshot(run.snapshot_id or "")
        selected = self._choose_risk_approved_candidate(
            candidates, ranking, risk
        )
        version = self._ensure_freeze_candidate(run, snapshot, selected)
        self._ensure_advice_report(
            run,
            snapshot,
            data_output,
            candidates,
            ranking,
            scores,
            risk,
            selected,
            version,
            mode="reference",
            discussion_outputs=discussion_outputs,
            anchor=anchor,
            anchor_tool=anchor_tool,
        )
        return "advice_report"

    def _ensure_reference_anchor_baseline(
        self,
        run: ResearchRun,
        snapshot: Snapshot,
        data_output: DataResearcherOutput,
    ) -> tuple[PortfolioCandidate, dict[str, Any]]:
        thresholds = self._effective_thresholds(data_output)
        tool_result = build_anchor_tool_result(
            snapshot,
            self.quant_engine,
            daily_mse_threshold=thresholds["anchor_daily_mse_threshold"],
            total_return_gap_threshold=thresholds[
                "anchor_total_return_gap_threshold"
            ],
        )
        if not tool_result.get("ok"):
            raise StageBlocked(
                "参考基金完整持仓基准构建失败："
                + str(tool_result.get("error") or "未返回可用结果")
            )
        anchor = PortfolioCandidate.model_validate(
            tool_result["anchor_candidate"]
        )
        anchor.run_id = run.run_id
        anchor.owner = "reference_fund_anchor"
        baseline = {
            "tool": "reference_fund_anchor_baseline",
            "ok": True,
            "anchor_candidate": anchor.model_dump(mode="json"),
            "anchor_metrics": tool_result.get("anchor_metrics"),
            "lookback_window": tool_result.get("lookback_window"),
            "notes": (
                "这是参考基金最近一期完整持仓基准，仅用于研究员2/3比较和报告；"
                "本次是自主策略研究，不执行研究员1的‘无重大调仓则跳过’分支。"
            ),
        }
        return anchor, baseline

    def _ensure_intent_r3(
        self,
        run: ResearchRun,
        snapshot: Snapshot,
        data_output: DataResearcherOutput,
    ) -> tuple[
        PortfolioResearcherOutput,
        list[PortfolioCandidate],
        dict[str, Any],
    ]:
        max_stock_weight = self._advice_cap(run, data_output)
        tool_result = build_intent_tool_result(
            snapshot,
            run.request,
            self.quant_engine,
            max_stock_weight=max_stock_weight,
        )
        output, candidates = self._ensure_simulation_stage(
            run=run,
            snapshot=snapshot,
            data_output=data_output,
            anchor=None,
            anchor_tool=None,
            agent="portfolio_researcher_3",
            stage="strategy_advice",
            tool_result=tool_result,
            allowed_universe=set(
                snapshot.user_universe or run.request.universe
            ),
            max_stock_weight=max_stock_weight,
            instruction=(
                "你是组合模拟研究员3。用户没有选择模仿基金，本次要根据 REQUEST 中的"
                "投资意向（选股范围、选股方式、可用资金、可接受波动等）构建推荐组合。"
                "TOOL_RESULTS.candidate_pool 是运行时从用户股票池构建并评估的候选。"
                "请从候选池中选择一个（确有必要时最多两个，按优先顺序）输出为"
                "proposals；如果用户提供了可用资金，请结合资金规模判断持有数量和"
                "权重方法，任何情况下持有数量不得超过 30 只；未提供可用资金时候选池"
                "按默认 8 只构建。请说明选择理由、与用户意向的匹配度和主要风险；"
                "不得手工修改权重或指标。"
            ),
        )
        return output, candidates, tool_result

    def _advice_cap(
        self,
        run: ResearchRun,
        data_output: DataResearcherOutput,
        anchor: PortfolioCandidate | None = None,
    ) -> float:
        constraints = data_output.simulation_constraints or {}
        raw = constraints.get("max_single_stock_weight")
        if raw is None:
            raw = constraints.get("max_stock_weight")
        try:
            if raw is not None:
                value = float(raw)
                if 0 < value <= 1:
                    return value
        except (TypeError, ValueError):
            pass
        cap = max(
            self.simulation_max_stock_weight,
            float(run.request.max_stock_weight),
        )
        if anchor is not None:
            cap = max(cap, max(anchor.stock_weights.values(), default=0.0))
        return cap

    def _reference_advice_cap(
        self,
        run: ResearchRun,
        data_output: DataResearcherOutput,
    ) -> float:
        """参考基金建议分支的单票上限。

        用户明确写在文本/请求中的单票上限必须生效；data_researcher 可以在安全
        范围内进一步收紧，但不能因为锚定组合单票较重而放宽用户约束。
        """

        constraints = data_output.simulation_constraints or {}
        raw = constraints.get("max_single_stock_weight")
        if raw is None:
            raw = constraints.get("max_stock_weight")
        data_cap = 1.0
        try:
            if raw is not None:
                value = float(raw)
                if 0 < value <= 1:
                    data_cap = value
        except (TypeError, ValueError):
            pass
        user_cap = max(
            0.001,
            min(1.0, float(run.request.max_stock_weight)),
        )
        return min(user_cap, data_cap)

    def _ensure_advice_risk(
        self,
        run: ResearchRun,
        snapshot: Snapshot,
        data_output: DataResearcherOutput,
        candidates: list[PortfolioCandidate],
        anchor: PortfolioCandidate | None,
        anchor_tool: dict[str, Any] | None,
        discussion_outputs: list[PortfolioResearcherOutput],
        *,
        mode: str,
        intent_tool_result: dict[str, Any] | None = None,
    ) -> RiskReview:
        output = self._audit_output(
            run.run_id,
            "risk_researcher",
            "pre_selection",
            RiskResearcherOutput,
        )
        expected = {item.candidate_id for item in candidates}
        if output is not None:
            reviewed = {
                item.candidate_id for item in output.candidate_reviews
            }
            if reviewed != expected:
                output = None
        ask_history: list[dict[str, Any]] = []
        risk_analyses: dict[str, Any] = {}
        for ask_round in range(3):
            risk_analyses = self._risk_analysis_map(snapshot, candidates)
            if output is None:
                self._begin(run, "pre_selection")
                sections: dict[str, Any] = {
                    "REQUEST": run.request,
                    "PARSED_INTENT": run.parsed_intent,
                    "INVESTMENT_INTENT": self._investment_intent_summary(
                        run.request, snapshot
                    ),
                    "DATA_RESEARCHER_OUTPUT": data_output,
                    "DATA_SNAPSHOT": self._portfolio_snapshot_summary(snapshot),
                    "DATA_QUALITY": snapshot.quality,
                    "FINAL_CANDIDATES": candidates,
                    "DISCUSSION_SUMMARY": {
                        "other_researchers": [
                            item.model_dump(mode="json")
                            for item in (discussion_outputs or [])
                        ]
                    },
                    "RISK_SCOPE": "pre_selection",
                    "TOOL_RESULTS": {
                        "tool": "risk.analyze",
                        "risk_analyses": risk_analyses,
                        "candidate_metrics": [
                            {
                                "candidate_id": item.candidate_id,
                                "metrics": (
                                    item.metrics.model_dump(mode="json")
                                    if item.metrics is not None
                                    else None
                                ),
                                "constraints_check": item.constraints_check,
                            }
                            for item in candidates
                        ],
                        "note": (
                            "risk.analyze 已独立复算波动率、最大回撤、集中度、因子暴露"
                            "（如有）和相对基金/基准指标。data_gaps 非空时，如属于"
                            "风险判断必需的数据，请 status=needs_more_data 并通过 ask "
                            "请求 data_researcher；否则在 limitations 记录。"
                        ),
                    },
                }
                if anchor is not None and anchor_tool is not None:
                    sections["ANCHOR_CHECK"] = {
                        "anchor_candidate": anchor.model_dump(mode="json"),
                        "anchor_tool_result": anchor_tool,
                    }
                if intent_tool_result is not None:
                    sections["CANDIDATE_TOOL_RESULT"] = intent_tool_result
                    if mode == "quant":
                        sections["SELECTION_PLAN"] = intent_tool_result.get(
                            "selection_plan"
                        )
                        sections["FACTOR_RESEARCH"] = {
                            "factor_analysis": intent_tool_result.get(
                                "factor_analysis"
                            ),
                            "missing_data": intent_tool_result.get("missing_data"),
                            "condition_notes": intent_tool_result.get(
                                "condition_notes"
                            ),
                        }
                if ask_history:
                    sections["ASK_RESULTS"] = ask_history
                if mode == "reference":
                    instruction = (
                        "逐候选独立审查本次自主策略研究：用户有明确的参考基金风格，"
                        "研究员2和3的候选偏向基金收益拟合与行业/策略匹配。请使用"
                        "TOOL_RESULTS.risk_analyses 中的风险指标、集中度、因子暴露和"
                        "相对参考基金偏离，核对候选与用户投资意向、可用资金和波动容忍、"
                        "参考基金画像/行业配置、权重集中度、现金/非股票处理、回看窗口和"
                        "时点约束；给出每个候选的 verdict 和整体结论。"
                    )
                elif mode == "quant":
                    instruction = (
                        "逐候选独立审查本次自主策略研究：用户没有模仿基金，候选来自"
                        "quant_research_researcher 的 stock-selection、因子挖掘与组合"
                        "构建。请使用 risk.analyze 的波动率、回撤、集中度、因子暴露"
                        "（如有）、相对基准收益和数据缺口，核对因子研究是否 PIT、"
                        "是否夸大短窗口 IC、选股范围、持有数量、单票上限、现金处理和"
                        "时点约束；给出每个候选的 verdict 和整体结论。"
                    )
                else:
                    instruction = (
                        "逐候选独立审查本次自主策略研究：用户没有模仿基金。"
                        "请结合 risk.analyze 工具结果核对选股范围、选股方式、可用资金、"
                        "持有数量、可接受波动、单票上限、现金处理、回看窗口和时点约束；"
                        "给出每个候选的 verdict 和整体结论。"
                    )
                output = self._call(
                    run=run,
                    agent="risk_researcher",
                    stage="pre_selection",
                    output_model=RiskResearcherOutput,
                    sections=sections,
                    instruction=instruction,
                    snapshot_id=snapshot.snapshot_id,
                )
                self._finish(run, "pre_selection")
            if output.status == "needs_more_data":
                if not output.ask:
                    raise StageBlocked("风控请求更多数据但未提供具体 ask")
                if ask_round >= 2:
                    raise StageBlocked("风控在三次数据请求后仍无法完成审查")
                snapshot, results, _ = self._process_data_requests(
                    run,
                    snapshot,
                    output.ask,
                    "risk_researcher",
                )
                ask_history.extend(results)
                output = None
                continue
            self._require_ok(output)
            break
        if output is None:
            raise StageBlocked("风控在数据请求后仍未返回审查结果")
        self._require_ok(output)
        reviewed = {item.candidate_id for item in output.candidate_reviews}
        if reviewed != expected:
            raise StageBlocked("风控未逐一覆盖全部自主策略候选")
        review = output.to_review(run.run_id)
        review.review_id = f"RISK-{run.run_id}-PRE-SELECTION"
        review.risk_analysis = risk_analyses
        if mode == "reference" and run.parsed_intent is not None:
            raw_target = (run.parsed_intent.constraints or {}).get(
                "target_holding_count"
            )
            try:
                target_count = int(raw_target) if raw_target is not None else None
            except (TypeError, ValueError):
                target_count = None
            if target_count:
                over_limit = [
                    candidate.candidate_id
                    for candidate in candidates
                    if sum(
                        1
                        for weight in candidate.stock_weights.values()
                        if weight > 0
                    )
                    > target_count
                ]
                if over_limit:
                    note = (
                        "参考基金分支按既定流程围绕参考基金完整持仓/行业配置构建，"
                        f"未执行用户“最多 {target_count} 只”的持有数量限制；"
                        f"候选 {','.join(over_limit)} 的持有数量超过该限制。"
                    )
                    review.limitations = list(
                        dict.fromkeys([*review.limitations, note])
                    )
        self.store.save_risk_review(review)
        if review.overall_verdict == "reject":
            raise StageBlocked("风控整体拒绝，禁止进入冻结")
        return review

    def _risk_analysis_map(
        self,
        snapshot: Snapshot,
        candidates: list[PortfolioCandidate],
    ) -> dict[str, Any]:
        analyses: dict[str, Any] = {}
        for candidate in candidates:
            analyses[candidate.candidate_id] = analyze_risk(
                snapshot,
                candidate,
                quant_engine=self.quant_engine,
            )
        return analyses

    def _ensure_advice_report(
        self,
        run: ResearchRun,
        snapshot: Snapshot,
        data_output: DataResearcherOutput,
        candidates: list[PortfolioCandidate],
        ranking: list[str],
        scores: dict[str, int],
        risk: RiskReview,
        selected: PortfolioCandidate,
        version: PortfolioVersion,
        *,
        mode: str,
        discussion_outputs: list[PortfolioResearcherOutput] | None = None,
        anchor: PortfolioCandidate | None = None,
        anchor_tool: dict[str, Any] | None = None,
        intent_tool_result: dict[str, Any] | None = None,
        r3_output: PortfolioResearcherOutput | None = None,
        quant_output: QuantResearchResearcherOutput | None = None,
    ) -> None:
        if any(
            item.report_type == "advice_report"
            for item in self.store.list_reports(run.run_id)
        ):
            return
        self._begin(run, "advice_report")
        try:
            visualization = build_advice_visualization(
                snapshot,
                selected,
                self.report_dir / run.run_id,
            )
        except Exception as exc:
            visualization = {
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
                "attachments": [],
                "markdown": "",
                "summary": {},
            }
        constraint_limitations: list[str] = []
        if mode == "reference" and run.parsed_intent is not None:
            target_count = (run.parsed_intent.constraints or {}).get(
                "target_holding_count"
            )
            held_count = sum(
                1 for weight in selected.stock_weights.values() if weight > 0
            )
            try:
                target_count_int = int(target_count) if target_count is not None else None
            except (TypeError, ValueError):
                target_count_int = None
            if target_count_int and held_count > target_count_int:
                constraint_limitations.append(
                    "参考基金分支按既定流程围绕参考基金完整持仓/行业配置构建，"
                    f"未将候选截断到用户偏好的 {target_count_int} 只；"
                    f"当前候选实际持有 {held_count} 只。"
                )
        sections: dict[str, Any] = {
            "USER_REQUEST": run.request,
            "PARSED_INTENT": run.parsed_intent,
            "INVESTMENT_INTENT": self._investment_intent_summary(
                run.request, snapshot
            ),
            "DATA_RESEARCHER_OUTPUT": data_output,
            "DATA_SNAPSHOT": self._portfolio_snapshot_summary(snapshot),
            "DATA_QUALITY": snapshot.quality,
            "RISK_REVIEW": risk,
            "FINAL_SELECTED_CANDIDATE": selected,
            "FROZEN_VERSION": version,
            "VISUALIZATION": {
                **visualization.get("summary", {}),
                "chart_available": visualization.get("ok"),
                "chart_error": visualization.get("error"),
            },
            "ASK_HISTORY": (snapshot.additional_data or {}).get(
                "ask_history", []
            ),
            "CONSTRAINT_LIMITATIONS": constraint_limitations,
        }
        if mode == "reference":
            assert anchor is not None
            sections.update(
                {
                    "REFERENCE_FUND": {
                        "reference_fund_code": snapshot.reference_fund_code,
                        "reference_fund_name": snapshot.reference_fund_name,
                        "fund_type": snapshot.fund_type,
                        "fund_benchmark": snapshot.fund_benchmark,
                        "investment_strategy": snapshot.investment_strategy,
                        "investment_objective": snapshot.investment_objective,
                        "complete_report_kind": snapshot.complete_report_kind,
                        "complete_report_id": snapshot.complete_report_id,
                        "complete_report_availability_date": (
                            snapshot.complete_report_availability_date.isoformat()
                            if snapshot.complete_report_availability_date
                            else None
                        ),
                        "industry_allocation": [
                            item.model_dump(mode="json")
                            for item in snapshot.industry_allocation
                        ],
                        "bond_holdings": [
                            item.model_dump(mode="json")
                            for item in snapshot.bond_holdings
                        ],
                        "asset_allocation": [
                            item.model_dump(mode="json")
                            for item in snapshot.asset_allocation
                        ],
                        "anchor_candidate": anchor.model_dump(mode="json"),
                        "anchor_tool_result": anchor_tool,
                    },
                    "CANDIDATES_AND_SCORES": candidates,
                    "DISCUSSION_SUMMARY": [
                        item.model_dump(mode="json")
                        for item in (discussion_outputs or [])
                    ],
                    "SELECTION": {
                        "ranking": ranking,
                        "borda_scores": scores,
                        "selected_candidate_id": selected.candidate_id,
                        "risk_overall_verdict": risk.overall_verdict,
                        "candidate_verdicts": [
                            item.model_dump(mode="json")
                            for item in risk.candidate_reviews
                        ],
                    },
                    "WEIGHT_CHANGE_ANALYSIS": self._weight_change_summary(
                        snapshot, anchor, selected
                    ),
                }
            )
            instruction = (
                "请生成自主策略投资组合建议报告（advice_report）。用户先提出自己的"
                "投资意向，又选择了模仿参考基金。报告应包含：用户投资意向与约束；"
                "参考基金的业绩基准、投资策略、行业配置和完整持仓基准；研究员2与3的"
                "候选及讨论/风控结论；最终推荐组合及其权重；与参考基金完整持仓的"
                "权重/行业偏离和对用户资金、波动容忍、选股范围的匹配度；局限与风险。"
                "请使用 VISUALIZATION 解读窗口内组合、参考基金和跟踪指数/默认中证500"
                "的收益与偏离，并填写 chart_notes；图表附件由运行时插入。"
                "如果 CONSTRAINT_LIMITATIONS 非空，必须在报告中明确说明未执行的用户约束，"
                "不得声称已全部满足用户要求。"
                "必须明确这是研究性模拟推荐，不是基金真实持仓或交易建议。"
            )
        elif mode == "quant":
            sections.update(
                {
                    "CANDIDATE_POOL": (
                        (intent_tool_result or {}).get("candidate_pool") or []
                    ),
                    "SELECTION_PLAN": (
                        (intent_tool_result or {}).get("selection_plan") or {}
                    ),
                    "FACTOR_RESEARCH": {
                        "tool": (intent_tool_result or {}).get("tool"),
                        "factor_analysis": (
                            (intent_tool_result or {}).get("factor_analysis") or {}
                        ),
                        "missing_data": (
                            (intent_tool_result or {}).get("missing_data") or []
                        ),
                        "condition_notes": (
                            (intent_tool_result or {}).get("condition_notes") or []
                        ),
                        "fallback_applied": (
                            (intent_tool_result or {}).get("fallback_applied")
                        ),
                    },
                    "QUANT_RESEARCHER_OUTPUT": (
                        quant_output.model_dump(mode="json")
                        if quant_output is not None
                        else None
                    ),
                    "HOLDING_COUNT_POLICY": {
                        "rule": (
                            "无参考基金的自主策略由 quant_research_researcher 构建；"
                            "未提供可用资金时默认最多 8 只，任何情况下不超过 30 只。"
                        ),
                        "target_holding_count": (
                            selected.construction_parameters.get(
                                "target_holding_count"
                            )
                        ),
                    },
                    "SELECTION": {
                        "ranking": ranking,
                        "selected_candidate_id": selected.candidate_id,
                        "risk_overall_verdict": risk.overall_verdict,
                        "candidate_verdicts": [
                            item.model_dump(mode="json")
                            for item in risk.candidate_reviews
                        ],
                    },
                }
            )
            instruction = (
                "请生成自主策略投资组合建议报告（advice_report）。用户没有模仿基金，"
                "组合由 quant_research_researcher 通过 stock-selection、因子挖掘和"
                "沙盒评估构建，研究员1/2/3未参与。报告应包含：研究总监解析的用户意图、"
                "核心条件和歧义；选股与筛选条件；因子方向、Rank IC/ICIR、可用因子与"
                "数据限制；候选池比较和选择理由；最终推荐组合、权重、指标和因子暴露"
                "（如有）；持有数量规则（无资金默认8只、任何情况下不超过30只）；"
                "主要风险、数据限制和免责声明。请使用 VISUALIZATION 解读窗口内组合"
                "与跟踪指数/默认中证500的收益比较，并填写 chart_notes；图表附件由运行时"
                "插入。必须明确这是研究性模拟推荐，不构成投资建议。"
            )
        else:
            sections.update(
                {
                    "CANDIDATE_POOL": (
                        (intent_tool_result or {}).get("candidate_pool") or []
                    ),
                    "HOLDING_COUNT_POLICY": (
                        (intent_tool_result or {}).get("holding_count_policy") or {}
                    ),
                    "R3_OUTPUT": (
                        r3_output.model_dump(mode="json")
                        if r3_output is not None
                        else None
                    ),
                    "SELECTION": {
                        "selected_candidate_id": selected.candidate_id,
                        "risk_overall_verdict": risk.overall_verdict,
                        "candidate_verdicts": [
                            item.model_dump(mode="json")
                            for item in risk.candidate_reviews
                        ],
                    },
                }
            )
            instruction = (
                "请生成自主策略投资组合建议报告（advice_report）。用户没有选择模仿"
                "基金，研究员3根据投资意向构建了组合。报告应包含：用户投资意向"
                "（选股范围、选股方式、可用资金、可接受波动等）；持有数量的确定"
                "依据和规则（未提供资金默认8只、任何情况下不超过30只）；候选池"
                "比较；最终推荐组合、权重方法、指标和选择理由；主要风险、数据"
                "限制和免责声明。请使用 VISUALIZATION 解读窗口内组合与基准指数"
                "收益比较并填写 chart_notes。必须明确这是研究性模拟推荐，不构成投资建议。"
            )
        output = self._call(
            run=run,
            agent="report_editor",
            stage="advice_report",
            output_model=ReportEditorOutput,
            sections=sections,
            instruction=instruction,
            snapshot_id=snapshot.snapshot_id,
        )
        self._require_ok(output)
        if output.report_type != "advice_report":
            raise StageBlocked("报告编辑员在自主策略路径返回了错误的报告类型")
        markdown = output.markdown.rstrip()
        viz_parts: list[str] = []
        if visualization.get("ok"):
            viz_parts.append(str(visualization.get("markdown") or "").strip())
        elif visualization.get("error"):
            viz_parts.append(
                "### 可视化说明\n\n本次无法生成组合图表："
                + str(visualization.get("error"))
            )
        if output.chart_notes:
            viz_parts.append("### 图表解读\n\n" + output.chart_notes.strip())
        if viz_parts:
            markdown = self._insert_visualization_section(
                markdown, "\n\n".join(item for item in viz_parts if item)
            )
        if constraint_limitations:
            markdown = (
                markdown
                + "\n\n### 约束说明\n\n"
                + "\n".join(f"- {item}" for item in constraint_limitations)
            )
        attachments = list(visualization.get("attachments") or [])
        artifact = self.report_writer.write(
            run.run_id,
            "advice_report",
            output.title,
            markdown,
            self.report_dir / run.run_id,
            attachments=attachments,
        )
        self.store.save_report(artifact)
        self._finish(
            run,
            "advice_report",
            {
                "report_id": artifact.report_id,
                "attachments": attachments,
            },
        )

    @staticmethod
    def _investment_intent_summary(
        request: TaskRequest,
        snapshot: Snapshot,
    ) -> dict[str, Any]:
        return {
            "investment_scope": request.investment_scope,
            "selection_method": request.strategy_template,
            "stock_universe": list(
                snapshot.user_universe or request.universe
            ),
            "available_capital": request.available_capital,
            "volatility_tolerance": request.volatility_tolerance,
            "investment_notes": request.investment_notes,
            "reference_fund_code": snapshot.reference_fund_code,
            "reference_fund_name": snapshot.reference_fund_name,
            "max_holdings": 30,
            "default_holdings_without_capital": 8,
        }

    def _ensure_simulation_stage(
        self,
        *,
        run: ResearchRun,
        snapshot: Snapshot,
        data_output: DataResearcherOutput,
        anchor: PortfolioCandidate,
        anchor_tool: dict[str, Any],
        agent: str,
        stage: str,
        tool_result: dict[str, Any],
        allowed_universe: set[str],
        max_stock_weight: float,
        instruction: str,
    ) -> tuple[PortfolioResearcherOutput, list[PortfolioCandidate]]:
        if not tool_result.get("ok"):
            raise StageBlocked(
                f"{agent}/{stage} 候选构建工具失败："
                + str(tool_result.get("error") or "无可用候选")
            )
        pool = {
            item["candidate_id"]: PortfolioCandidate.model_validate(item)
            for item in tool_result["candidate_pool"]
        }
        for candidate in pool.values():
            candidate.run_id = run.run_id
            candidate.owner = agent
        output = self._audit_output(run.run_id, agent, stage, PortfolioResearcherOutput)
        if output is not None:
            if not output.proposals or any(
                proposal.candidate_id not in pool for proposal in output.proposals
            ):
                output = None
        if output is None:
            self._begin(run, stage)
            sections: dict[str, Any] = {
                "TOOL_RESULTS": tool_result,
                "DATA_RESEARCHER_OUTPUT": data_output,
                "DATA_SNAPSHOT": self._portfolio_snapshot_summary(snapshot),
                "REQUEST": run.request,
            }
            if anchor is not None and anchor_tool is not None:
                sections["ANCHOR_CHECK"] = {
                    "anchor_candidate": anchor.model_dump(mode="json"),
                    "anchor_tool_result": anchor_tool,
                }
            output = self._call(
                run=run,
                agent=agent,
                stage=stage,
                output_model=PortfolioResearcherOutput,
                sections=sections,
                instruction=instruction,
                snapshot_id=snapshot.snapshot_id,
            )
            self._finish(
                run,
                stage,
                {
                    "selected_candidate_ids": [
                        item.candidate_id for item in output.proposals
                    ]
                },
            )
        self._require_ok(output)
        selected: list[PortfolioCandidate] = []
        for proposal in output.proposals:
            base = pool.get(proposal.candidate_id)
            if base is None:
                raise StageBlocked(
                    f"{agent}/{stage} 选择了工具结果之外的候选 {proposal.candidate_id}"
                )
            merged = base.model_copy(deep=True)
            if proposal.rationale:
                merged.rationale = proposal.rationale
            if proposal.key_risks:
                merged.key_risks = list(proposal.key_risks)
            if proposal.assumptions:
                merged.assumptions = list(proposal.assumptions)
            merged.confidence = proposal.confidence
            try:
                merged = evaluate_simulation_candidate(
                    snapshot,
                    merged,
                    self.quant_engine,
                    allowed_universe=allowed_universe,
                    max_stock_weight=max_stock_weight,
                )
            except Exception as exc:
                raise StageBlocked(
                    f"{agent}/{stage} 候选 {merged.candidate_id} 校验失败：{exc}"
                ) from exc
            merged.run_id = run.run_id
            merged.owner = agent
            self.store.save_candidate(run.run_id, merged)
            selected.append(merged)
        if not selected:
            recommended = tool_result.get("recommended_candidate_id")
            if recommended and recommended in pool:
                candidate = pool[recommended]
                try:
                    candidate = evaluate_simulation_candidate(
                        snapshot,
                        candidate,
                        self.quant_engine,
                        allowed_universe=allowed_universe,
                        max_stock_weight=max_stock_weight,
                    )
                except Exception as exc:
                    raise StageBlocked(f"{agent}/{stage} 推荐候选校验失败：{exc}") from exc
                candidate.run_id = run.run_id
                candidate.owner = agent
                self.store.save_candidate(run.run_id, candidate)
                selected.append(candidate)
            else:
                raise StageBlocked(f"{agent}/{stage} 未选择任何候选")
        return output, selected

    def _simulation_cap(
        self,
        run: ResearchRun,
        data_output: DataResearcherOutput,
        anchor: PortfolioCandidate,
    ) -> float:
        constraints = data_output.simulation_constraints or {}
        raw = constraints.get("max_single_stock_weight")
        if raw is None:
            raw = constraints.get("max_stock_weight")
        try:
            if raw is not None:
                value = float(raw)
                if 0 < value <= 1:
                    return value
        except (TypeError, ValueError):
            pass
        return max(
            self.simulation_max_stock_weight,
            float(run.request.max_stock_weight),
            max(anchor.stock_weights.values(), default=0.0),
        )

    @staticmethod
    def _constraint_value(value: Any, default: float, upper_bound: float) -> float:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return default
        if 0 < number <= upper_bound:
            return number
        return default

    def _effective_thresholds(
        self,
        data_output: DataResearcherOutput,
    ) -> dict[str, float]:
        constraints = data_output.simulation_constraints or {}
        return {
            "anchor_daily_mse_threshold": self._constraint_value(
                constraints.get("anchor_daily_mse_threshold"),
                self.anchor_daily_mse_threshold,
                0.01,
            ),
            "anchor_total_return_gap_threshold": self._constraint_value(
                constraints.get("anchor_total_return_gap_threshold"),
                self.anchor_total_return_gap_threshold,
                0.5,
            ),
            "simulation_daily_mse_threshold": self._constraint_value(
                constraints.get("simulation_daily_mse_threshold"),
                self.simulation_daily_mse_threshold,
                0.01,
            ),
        }

    def _ensure_discussion(
        self,
        run: ResearchRun,
        snapshot: Snapshot,
        data_output: DataResearcherOutput,
        candidates: list[PortfolioCandidate],
        anchor: PortfolioCandidate,
        anchor_tool: dict[str, Any],
        *,
        agents: tuple[str, ...] = RESEARCHERS,
        instruction: str | None = None,
        focus: str | None = None,
    ) -> tuple[list[PortfolioResearcherOutput], list[str], dict[str, int]]:
        candidate_ids = [item.candidate_id for item in candidates]
        expected = set(candidate_ids)
        outputs: dict[str, PortfolioResearcherOutput | None] = {
            agent: self._audit_output(
                run.run_id,
                agent,
                "discussion",
                PortfolioResearcherOutput,
            )
            for agent in agents
        }
        for agent, output in outputs.items():
            if output is None:
                continue
            if (
                output.proposals
                or output.vote is None
                or set(output.vote.ranking) != expected
                or len(output.vote.ranking) != len(expected)
                or output.vote.preferred not in expected
            ):
                outputs[agent] = None
        if any(output is None for output in outputs.values()):
            self._begin(run, "discussion")
            sections = {
                "DATA_RESEARCHER_OUTPUT": data_output,
                "DATA_SNAPSHOT": self._portfolio_snapshot_summary(snapshot),
                "ANCHOR_CHECK": {
                    "anchor_candidate": anchor.model_dump(mode="json"),
                    "anchor_tool_result": anchor_tool,
                },
                "CANDIDATES": [
                    item.model_dump(mode="json") for item in candidates
                ],
                "REQUEST": run.request,
                "DISCUSSION_RULES": {
                    "must_rank_all_candidates": True,
                    "must_not_modify_or_add_candidates": True,
                    "focus": (
                        focus
                        or "比较日收益 MSE、总收益差、与完整披露持仓的权重偏离、"
                        "行业配置/投资策略一致性、风控可解释性。"
                    ),
                },
            }

            def invoke(agent: str) -> PortfolioResearcherOutput:
                return self._call(
                    run=run,
                    agent=agent,
                    stage="discussion",
                    output_model=PortfolioResearcherOutput,
                    sections=sections,
                    instruction=(
                        instruction
                        or "组合模拟研究员现在进入讨论选择。请对全部候选给出完整排序，"
                        "说明每个候选的主要优点、风险或质疑，并选出你认为最适合作为最终"
                        "模拟组合的一个。不得修改候选权重或新增候选，proposals 必须为空。"
                    ),
                    snapshot_id=snapshot.snapshot_id,
                )

            with ThreadPoolExecutor(
                max_workers=len(agents), thread_name_prefix="discussion"
            ) as executor:
                futures = {
                    agent: executor.submit(invoke, agent)
                    for agent, output in outputs.items()
                    if output is None
                }
                for agent, future in futures.items():
                    outputs[agent] = future.result()
            self._finish(
                run,
                "discussion",
                {"candidate_ids": candidate_ids},
            )

        ordered: list[PortfolioResearcherOutput] = []
        for agent in agents:
            output = outputs[agent]
            if output is None:
                raise StageBlocked(f"{agent} 缺少 discussion 输出")
            self._require_ok(output)
            if output.proposals:
                raise StageBlocked(f"{agent} 在 discussion 阶段违规修改候选")
            vote = output.vote
            if (
                vote is None
                or set(vote.ranking) != expected
                or len(vote.ranking) != len(expected)
                or vote.preferred not in expected
            ):
                raise StageBlocked(f"{agent} 未给出全部候选的有效排序")
            ordered.append(output)

        scores = {candidate_id: 0 for candidate_id in candidate_ids}
        for output in ordered:
            assert output.vote is not None
            for index, candidate_id in enumerate(output.vote.ranking):
                scores[candidate_id] += len(output.vote.ranking) - index
        by_id = {item.candidate_id: item for item in candidates}

        def tie_break(candidate_id: str) -> tuple[float, float, str]:
            metrics = by_id[candidate_id].metrics
            return (
                metrics.daily_mse
                if metrics and metrics.daily_mse is not None
                else float("inf"),
                abs(metrics.total_return_gap)
                if metrics and metrics.total_return_gap is not None
                else float("inf"),
                candidate_id,
            )

        ranking = sorted(
            candidate_ids,
            key=lambda candidate_id: (-scores[candidate_id], tie_break(candidate_id)),
        )
        return ordered, ranking, scores

    def _ensure_simulation_risk(
        self,
        run: ResearchRun,
        snapshot: Snapshot,
        data_output: DataResearcherOutput,
        candidates: list[PortfolioCandidate],
        anchor: PortfolioCandidate,
        anchor_tool: dict[str, Any],
        discussion_outputs: list[PortfolioResearcherOutput],
    ) -> RiskReview:
        output = self._audit_output(
            run.run_id,
            "risk_researcher",
            "pre_selection",
            RiskResearcherOutput,
        )
        expected = {item.candidate_id for item in candidates}
        if output is not None:
            reviewed = {item.candidate_id for item in output.candidate_reviews}
            if reviewed != expected:
                output = None
        ask_history: list[dict[str, Any]] = []
        risk_analyses: dict[str, Any] = {}
        for ask_round in range(3):
            risk_analyses = self._risk_analysis_map(snapshot, candidates)
            if output is None:
                self._begin(run, "pre_selection")
                sections: dict[str, Any] = {
                    "DATA_RESEARCHER_OUTPUT": data_output,
                    "DATA_SNAPSHOT": self._portfolio_snapshot_summary(snapshot),
                    "DATA_QUALITY": snapshot.quality,
                    "FINAL_CANDIDATES": candidates,
                    "DISCUSSION_SUMMARY": {
                        "anchor_check": anchor_tool,
                        "discussion_votes": [
                            item.model_dump(mode="json")
                            for item in discussion_outputs
                        ],
                    },
                    "ANCHOR_CHECK": {
                        "anchor_candidate": anchor.model_dump(mode="json"),
                        "anchor_tool_result": anchor_tool,
                    },
                    "RISK_SCOPE": "pre_selection",
                    "TOOL_RESULTS": {
                        "tool": "risk.analyze",
                        "risk_analyses": risk_analyses,
                        "candidate_metrics": [
                            {
                                "candidate_id": item.candidate_id,
                                "metrics": (
                                    item.metrics.model_dump(mode="json")
                                    if item.metrics is not None
                                    else None
                                ),
                                "constraints_check": item.constraints_check,
                            }
                            for item in candidates
                        ],
                        "note": (
                            "risk.analyze 已独立复算波动率、最大回撤、集中度、因子暴露"
                            "（如有）和相对目标基金偏离。data_gaps 非空时，如属于风险"
                            "判断必需的数据，请 status=needs_more_data 并通过 ask "
                            "请求 data_researcher；否则写入 limitations。"
                        ),
                    },
                }
                if ask_history:
                    sections["ASK_RESULTS"] = ask_history
                output = self._call(
                    run=run,
                    agent="risk_researcher",
                    stage="pre_selection",
                    output_model=RiskResearcherOutput,
                    sections=sections,
                    instruction=(
                        "逐候选独立审查基金模拟流程的时点、约束、回看窗口 MSE、权重偏离与"
                        "可解释性，并使用 risk.analyze 的波动、回撤、集中度、因子暴露和"
                        "相对目标基金偏离；给出每个候选的 verdict 和整体结论。本轮只有在"
                        "研究员1发现没有重大调仓时才跳过你，当前为存在差异的详细模拟路径。"
                    ),
                    snapshot_id=snapshot.snapshot_id,
                )
                self._finish(run, "pre_selection")
            if output.status == "needs_more_data":
                if not output.ask:
                    raise StageBlocked("风控请求更多数据但未提供具体 ask")
                if ask_round >= 2:
                    raise StageBlocked("风控在三次数据请求后仍无法完成审查")
                snapshot, results, _ = self._process_data_requests(
                    run,
                    snapshot,
                    output.ask,
                    "risk_researcher",
                )
                ask_history.extend(results)
                output = None
                continue
            self._require_ok(output)
            break
        if output is None:
            raise StageBlocked("风控在数据请求后仍未返回审查结果")
        self._require_ok(output)
        reviewed = {item.candidate_id for item in output.candidate_reviews}
        if reviewed != expected:
            raise StageBlocked("风控未逐一覆盖全部模拟候选")
        review = output.to_review(run.run_id)
        review.review_id = f"RISK-{run.run_id}-PRE-SELECTION"
        review.risk_analysis = risk_analyses
        self.store.save_risk_review(review)
        if review.overall_verdict == "reject":
            raise StageBlocked("风控整体拒绝，禁止进入冻结")
        return review

    @staticmethod
    def _choose_risk_approved_candidate(
        candidates: list[PortfolioCandidate],
        ranking: list[str],
        risk: RiskReview,
    ) -> PortfolioCandidate:
        by_id = {item.candidate_id: item for item in candidates}
        verdicts = {
            item.candidate_id: item.verdict for item in risk.candidate_reviews
        }
        for candidate_id in ranking:
            if verdicts.get(candidate_id) in {"approve", "approve_with_conditions"}:
                return by_id[candidate_id]
        raise StageBlocked("讨论排名靠前的候选均未获风控通过")

    def _ensure_freeze_candidate(
        self,
        run: ResearchRun,
        snapshot: Snapshot,
        candidate: PortfolioCandidate,
    ) -> PortfolioVersion:
        self._begin(run, "ledger_freeze")
        versions = self.store.list_versions(run.run_id)
        if run.version_id:
            version = self.store.get_version(run.version_id)
        elif versions:
            version = sorted(versions, key=lambda item: item.frozen_at)[-1]
        else:
            version = self.ledger.freeze(
                run.run_id,
                snapshot,
                candidate,
                run.request.initial_capital,
            )
            self.store.save_version(version)
        if (
            version.run_id != run.run_id
            or version.candidate_id != candidate.candidate_id
        ):
            raise StageBlocked("已持久化冻结版本与当前模拟选择不一致")
        run.version_id = version.version_id
        run.selected_candidate_id = candidate.candidate_id
        self.store.save_run(run)
        self._finish(
            run,
            "ledger_freeze",
            {"version_id": version.version_id, "candidate_id": candidate.candidate_id},
        )
        return version

    def _ensure_short_report(
        self,
        run: ResearchRun,
        snapshot: Snapshot,
        data_output: DataResearcherOutput,
        anchor_output: PortfolioResearcherOutput,
        anchor: PortfolioCandidate,
        anchor_tool: dict[str, Any],
        version: PortfolioVersion,
    ) -> None:
        if any(
            item.report_type == "short_report"
            for item in self.store.list_reports(run.run_id)
        ):
            return
        thresholds = self._effective_thresholds(data_output)
        self._begin(run, "short_report")
        output = self._call(
            run=run,
            agent="report_editor",
            stage="short_report",
            output_model=ReportEditorOutput,
            sections={
                "DATA_RESEARCHER_OUTPUT": data_output,
                "ANCHOR_CHECK": {
                    "anchor_candidate": anchor.model_dump(mode="json"),
                    "anchor_tool_result": anchor_tool,
                    "agent_assessment": (
                        anchor_output.anchor_assessment.model_dump(mode="json")
                        if anchor_output.anchor_assessment
                        else None
                    ),
                },
                "FROZEN_VERSION": version,
                "DATA_QUALITY": snapshot.quality,
                "LOOKBACK_AND_THRESHOLDS": {
                    "lookback_window": (
                        snapshot.lookback_window.model_dump(mode="json")
                        if snapshot.lookback_window
                        else None
                    ),
                    "daily_mse_threshold": thresholds["anchor_daily_mse_threshold"],
                    "abs_total_return_gap_threshold": thresholds[
                        "anchor_total_return_gap_threshold"
                    ],
                },
            },
            instruction=(
                "研究员1发现最近一期完整披露持仓与基金实际收益差异极小，判断没有重大调仓。"
                "请生成简短报告（short_report），markdown 控制在 1–3 句话：说明完整持仓"
                "报告期、回看窗口、日收益 MSE、总收益差、阈值、无重大调仓的判断，以及已"
                "采用该完整持仓作为冻结影子组合；不要展开长篇分析和交易建议。"
            ),
            snapshot_id=snapshot.snapshot_id,
        )
        self._require_ok(output)
        if output.report_type != "short_report":
            raise StageBlocked("报告编辑员在简短汇报路径返回了错误的报告类型")
        artifact = self.report_writer.write(
            run.run_id,
            "short_report",
            output.title,
            output.markdown,
            self.report_dir / run.run_id,
        )
        self.store.save_report(artifact)
        self._finish(run, "short_report", {"report_id": artifact.report_id})

    def _ensure_detailed_report(
        self,
        run: ResearchRun,
        snapshot: Snapshot,
        data_output: DataResearcherOutput,
        anchor_output: PortfolioResearcherOutput,
        anchor: PortfolioCandidate,
        anchor_tool: dict[str, Any],
        candidates: list[PortfolioCandidate],
        discussion_outputs: list[PortfolioResearcherOutput],
        ranking: list[str],
        scores: dict[str, int],
        risk: RiskReview,
        selected: PortfolioCandidate,
        version: PortfolioVersion,
    ) -> None:
        if any(
            item.report_type == "full_report"
            for item in self.store.list_reports(run.run_id)
        ):
            return
        thresholds = self._effective_thresholds(data_output)
        self._begin(run, "full_report")
        try:
            visualization = build_advice_visualization(
                snapshot,
                selected,
                self.report_dir / run.run_id,
            )
        except Exception as exc:
            visualization = {
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
                "attachments": [],
                "markdown": "",
                "summary": {},
            }
        output = self._call(
            run=run,
            agent="report_editor",
            stage="full_report",
            output_model=ReportEditorOutput,
            sections={
                "DATA_RESEARCHER_OUTPUT": data_output,
                "ANCHOR_CHECK": {
                    "anchor_candidate": anchor.model_dump(mode="json"),
                    "anchor_tool_result": anchor_tool,
                    "agent_assessment": (
                        anchor_output.anchor_assessment.model_dump(mode="json")
                        if anchor_output.anchor_assessment
                        else None
                    ),
                },
                "CANDIDATES_AND_SCORES": candidates,
                "DISCUSSION_SUMMARY": [
                    item.model_dump(mode="json") for item in discussion_outputs
                ],
                "RISK_REVIEW": risk,
                "FINAL_SELECTED_CANDIDATE": selected,
                "SELECTION": {
                    "ranking": ranking,
                    "borda_scores": scores,
                    "selected_candidate_id": selected.candidate_id,
                    "risk_overall_verdict": risk.overall_verdict,
                    "candidate_verdicts": [
                        item.model_dump(mode="json") for item in risk.candidate_reviews
                    ],
                },
                "WEIGHT_CHANGE_ANALYSIS": self._weight_change_summary(
                    snapshot, anchor, selected
                ),
                "FROZEN_VERSION": version,
                "DATA_QUALITY": snapshot.quality,
                "VISUALIZATION": {
                    **visualization.get("summary", {}),
                    "chart_available": visualization.get("ok"),
                    "chart_error": visualization.get("error"),
                },
                "LOOKBACK_AND_THRESHOLDS": {
                    "lookback_window": (
                        snapshot.lookback_window.model_dump(mode="json")
                        if snapshot.lookback_window
                        else None
                    ),
                    "anchor_daily_mse_threshold": thresholds[
                        "anchor_daily_mse_threshold"
                    ],
                    "anchor_total_return_gap_threshold": thresholds[
                        "anchor_total_return_gap_threshold"
                    ],
                    "simulation_daily_mse_threshold": thresholds[
                        "simulation_daily_mse_threshold"
                    ],
                },
            },
            instruction=(
                "请生成详细的模拟组合报告：先给出「一句话总结」，随后给出「数据边界」说明，"
                "再展开最近一期完整披露持仓与基金实际收益之间的差异、研究员2/3的模拟候选、"
                "讨论与风控结论，以及最终选中的模拟组合；结合 WEIGHT_CHANGE_ANALYSIS 分析基金经理"
                "可能的持仓变动（增持、减持、新增、退出及行业变化），汇报每只可能变动的股票时"
                "必须同时写出股票代码和股票名称（例如 600519 贵州茅台），并明确区分披露事实、"
                "模拟推断与模型估计。请使用 VISUALIZATION 解读窗口内模拟组合、目标基金和跟踪指数/"
                "默认中证500的收益率与偏离，并填写 chart_notes；组合可视化图表将由运行时自动插入"
                "「一句话总结」之后、「数据边界」之前。不得把模拟组合写成基金真实持仓，不得提供交易建议。"
            ),
            snapshot_id=snapshot.snapshot_id,
        )
        self._require_ok(output)
        if output.report_type != "full_report":
            raise StageBlocked("报告编辑员在详细路径返回了错误的报告类型")
        markdown = output.markdown.rstrip()
        viz_parts: list[str] = []
        if visualization.get("ok"):
            viz_parts.append(str(visualization.get("markdown") or "").strip())
        elif visualization.get("error"):
            viz_parts.append(
                "### 可视化说明\n\n本次无法生成组合图表："
                + str(visualization.get("error"))
            )
        if output.chart_notes:
            viz_parts.append("### 图表解读\n\n" + output.chart_notes.strip())
        if viz_parts:
            markdown = self._insert_visualization_section(
                markdown, "\n\n".join(item for item in viz_parts if item)
            )
        attachments = list(visualization.get("attachments") or [])
        artifact = self.report_writer.write(
            run.run_id,
            "full_report",
            output.title,
            markdown,
            self.report_dir / run.run_id,
            attachments=attachments,
        )
        self.store.save_report(artifact)
        self._finish(
            run,
            "full_report",
            {"report_id": artifact.report_id, "attachments": attachments},
        )

    @staticmethod
    def _insert_visualization_section(markdown: str, viz_block: str) -> str:
        block = viz_block.strip()
        if not block:
            return markdown
        boundary = re.search(r"(?m)^#{2,3}\s*[^\n]*数据边界", markdown)
        if boundary:
            before = markdown[: boundary.start()].rstrip()
            after = markdown[boundary.start() :].lstrip()
            return f"{before}\n\n{block}\n\n{after}" if before else f"{block}\n\n{after}"
        summary_head = re.search(
            r"(?m)^#{2,3}\s*[^\n]*(?:一句话总结|执行摘要|核心结论)[^\n]*\n", markdown
        )
        if summary_head:
            next_head = re.search(r"(?m)^#{2,3}\s+", markdown[summary_head.end() :])
            if next_head:
                pos = summary_head.end() + next_head.start()
                before = markdown[:pos].rstrip()
                after = markdown[pos:].lstrip()
                return f"{before}\n\n{block}\n\n{after}"
        first_sub = re.search(r"(?m)^#{2,3}\s+", markdown)
        if first_sub and first_sub.start() > 0:
            before = markdown[: first_sub.start()].rstrip()
            after = markdown[first_sub.start() :].lstrip()
            return f"{before}\n\n{block}\n\n{after}"
        return f"{markdown.rstrip()}\n\n{block}" if markdown.strip() else block

    @staticmethod
    def _stock_name_map(snapshot: Snapshot) -> dict[str, str]:
        names: dict[str, str] = {}
        for holding in [*snapshot.holdings, *snapshot.latest_quarterly_holdings]:
            name = str(getattr(holding, "name", "") or "").strip()
            if holding.symbol and name and name != holding.symbol:
                names[holding.symbol] = name
        for symbol, meta in (snapshot.stock_metadata or {}).items():
            if symbol in names or not isinstance(meta, dict):
                continue
            for key in ("name", "stock_name", "名称", "简称"):
                candidate = str(meta.get(key) or "").strip()
                if candidate and candidate != symbol:
                    names[symbol] = candidate
                    break
        return names

    @classmethod
    def _weight_change_summary(
        cls,
        snapshot: Snapshot,
        anchor: PortfolioCandidate,
        selected: PortfolioCandidate,
    ) -> dict[str, Any]:
        anchor_weights = dict(anchor.stock_weights)
        selected_weights = dict(selected.stock_weights)
        stock_names = cls._stock_name_map(snapshot)
        symbols = sorted(set(anchor_weights) | set(selected_weights))
        changes = []
        for symbol in symbols:
            before = float(anchor_weights.get(symbol, 0.0))
            after = float(selected_weights.get(symbol, 0.0))
            delta = after - before
            if abs(delta) > 1e-9:
                stock_name = stock_names.get(symbol, "")
                changes.append({
                    "symbol": symbol,
                    "name": stock_name,
                    "display": f"{symbol} {stock_name}".strip(),
                    "industry": snapshot.stock_industries.get(symbol),
                    "anchor_weight": round(before, 8),
                    "selected_weight": round(after, 8),
                    "delta": round(delta, 8),
                    "direction": "增持" if delta > 0 else "减持",
                })
        changes.sort(key=lambda item: abs(item["delta"]), reverse=True)

        def industry_totals(weights: dict[str, float]) -> dict[str, float]:
            totals: dict[str, float] = {}
            for symbol, weight in weights.items():
                industry = snapshot.stock_industries.get(symbol) or "未分类"
                totals[industry] = totals.get(industry, 0.0) + float(weight)
            return {
                industry: round(weight, 8)
                for industry, weight in sorted(totals.items())
            }

        return {
            "anchor_cash_weight": round(anchor.cash_weight, 8),
            "selected_cash_weight": round(selected.cash_weight, 8),
            "changed_symbol_count": len(changes),
            "changes": changes[:50],
            "industry_anchor": industry_totals(anchor_weights),
            "industry_selected": industry_totals(selected_weights),
            "note": (
                "以上差异用于分析可能的持仓变动，属于模拟推断，不是基金真实调仓证据。"
            ),
        }

    def run_daily_monitor(self, version_id: str, monitor_date: date) -> DailyMonitorMetrics:
        version = self.store.get_version(version_id)
        if version.status != "frozen":
            raise ValueError("只能监测 frozen 状态的组合版本")
        if monitor_date < version.monitor_start:
            raise ValueError("monitor_date 不能早于版本 monitor_start")
        run = self.store.get_run(version.run_id)
        run.status = "running"
        run.error = None
        self.store.save_run(run)
        try:
            metrics = self._saved_monitor(version_id, monitor_date)
            if metrics is None:
                self._daily_refresh(run, version, monitor_date)
                metrics = self._deterministic_monitor(run, version, monitor_date)
            risk = self._daily_risk(run, version, metrics)
            director = self._daily_director(run, version, metrics, risk)
            self._daily_report(run, version, metrics, risk, director)
            run.status = "completed"
            run.current_stage = "daily_brief"
            run.error = None
            self.store.save_run(run)
            self.store.append_event(
                WorkflowEvent(
                    run_id=run.run_id,
                    stage="daily_brief",
                    status="completed",
                    payload={"monitor_id": metrics.monitor_id, "monitor_date": monitor_date.isoformat()},
                )
            )
            return metrics
        except StageBlocked as exc:
            run.status = "blocked"
            run.error = str(exc)
            self.store.save_run(run)
            self.store.append_event(
                WorkflowEvent(
                    run_id=run.run_id,
                    stage=run.current_stage,
                    status="blocked",
                    payload={"error": str(exc)},
                )
            )
            raise RuntimeError(str(exc)) from exc
        except Exception as exc:
            run.status = "failed"
            run.error = f"{exc.__class__.__name__}: {exc}"
            self.store.save_run(run)
            self.store.append_event(
                WorkflowEvent(
                    run_id=run.run_id,
                    stage=run.current_stage,
                    status="failed",
                    payload={"error": run.error},
                )
            )
            raise

    def _ensure_intake(self, run: ResearchRun) -> ResearchDirectorOutput:
        output = self._audit_output(run.run_id, "research_director", "intake", ResearchDirectorOutput)
        if output is None:
            self._begin(run, "intake")
            output = self._call(
                run=run,
                agent="research_director",
                stage="intake",
                output_model=ResearchDirectorOutput,
                sections={
                    "USER_REQUEST": run.request,
                    "KNOWN_STATE": {"status": run.status, "snapshot_available": False},
                    "INTAKE_COMPLETION_RULES": {
                        "fund_code_is_sufficient": run.request.task_mode == "fund_shadow" and bool(run.request.target_fund_code),
                        "portfolio_input_is_sufficient": (
                            run.request.task_mode == "portfolio_build"
                            and bool(
                                run.request.universe
                                or run.request.reference_fund_code
                            )
                        ),
                        "normal_empty_snapshot": True,
                        "natural_language_present": bool(
                            run.request.user_request_text
                        ),
                        "default_universe_available_for_portfolio_build": True,
                        "deferred_to_snapshot": [
                            "target_fund_name",
                            "share_class",
                            "universe",
                            "anchor_report_id",
                            "proxy_policy",
                        ],
                    },
                },
                instruction=(
                    "执行 intake：核对结构化请求的模式、基金代码、窗口和约束。"
                    "data_snapshot_id 为空且 snapshot_available=false 是正常初始状态，不得阻断。"
                    "基金名称、份额类别、股票池、锚定报告和模拟规则由后续 data_researcher snapshot 补全。"
                    "若 user_request_text 非空，必须解析自然语言并输出 parsed_intent："
                    "summary、reference_fund_code、universe、investment_scope、"
                    "selection_method、available_capital、volatility_tolerance、"
                    "core_conditions、constraints、ambiguities、assumptions。"
                    "用户未给具体股票代码时不需要阻断，系统会使用默认研究股票池；"
                    "但用户若明确表示不模仿基金，reference_fund_code 必须为 null。"
                    "fund_shadow 已提供非空基金代码且窗口约束有效时必须 status=ok；"
                    "portfolio_build 已提供股票池、参考基金代码、自然语言需求之一且窗口约束有效时也必须 status=ok；"
                    "没有参考基金时将直接进入 quant_research_researcher 的 stock_selection 与 factor_research，"
                    "有参考基金时保持研究员 2/3 流程。不得生成候选。"
                ),
                snapshot_id=None,
            )
            self._finish(run, "intake")
        self._require_ok(output)
        return output

    def _ensure_snapshot(
        self,
        run: ResearchRun,
        intake: ResearchDirectorOutput,
    ) -> tuple[Snapshot, DataResearcherOutput]:
        snapshot: Snapshot | None = None
        if run.snapshot_id:
            snapshot = self.store.get_snapshot(run.snapshot_id)
        output = self._audit_output(run.run_id, "data_researcher", "snapshot", DataResearcherOutput)
        stale_snapshot = False
        if snapshot is not None:
            if (
                run.request.task_mode == "fund_shadow"
                and snapshot.lookback_window is None
            ):
                # 旧版本快照缺少完整持仓、行业配置和回看窗口，不能用于新的基金模拟流程。
                stale_snapshot = True
            if (
                run.request.task_mode == "portfolio_build"
                and (
                    snapshot.reference_fund_code
                    != run.request.reference_fund_code
                    or (
                        list(snapshot.user_universe)
                        != list(run.request.universe)
                        and not snapshot.additional_data.get("ask_history")
                    )
                    or snapshot.lookback_window is None
                    or snapshot.benchmark_index_code is None
                )
            ):
                # 旧自主策略快照没有留下用户股票池/参考基金/回看窗口时，重新构建。
                stale_snapshot = True
        if stale_snapshot:
            snapshot = None
            output = None
        if run.request.task_mode == "portfolio_build":
            if not run.request.reference_fund_code:
                snapshot_instruction = (
                    "校验运行时真实快照并给出 eligible、质量检查和交接限制。"
                    "本次是 portfolio_build 自主策略研究，用户没有模仿基金；"
                    "请从 DATA_SNAPSHOT 中总结研究总监解析的用户需求、用户股票池、"
                    "筛选条件、行业分布、基准指数、回看窗口和数据覆盖，"
                    "不要编造基金名称、业绩基准或基金持仓；输出 simulation_rules，"
                    "明确组合将由 quant_research_researcher 通过 stock-selection 与"
                    "因子挖掘构建（研究员1/2/3不参与）、无资金默认8只/任何情况下不超过30只、"
                    "单票上限、回看窗口、基准指数和时点限制。"
                )
            else:
                snapshot_instruction = (
                    "校验运行时真实快照并给出 eligible、质量检查和交接限制。"
                    "本次是 portfolio_build 自主策略研究，用户选择模仿参考基金；"
                    "请从 DATA_SNAPSHOT 中总结参考基金的业绩基准、跟踪指数或默认中证500基准、"
                    "投资策略、投资目标、"
                    "完整持仓/行业配置，以及用户股票池、行业分布和回看窗口；"
                    "输出 simulation_rules，明确股票池范围、参考基金用途、研究员2"
                    "以参考基金完整持仓为起点、研究员3优先使用用户股票池、单票上限、"
                    "回看窗口和时点限制。"
                )
        else:
            snapshot_instruction = (
                "校验运行时真实快照并给出 eligible、质量检查和交接限制；同时从"
                "DATA_SNAPSHOT 中总结 fund_profile（基金类型、业绩比较基准、"
                "投资策略、投资目标）、holdings_snapshot（锚定的完整持仓报告期、"
                "可得日、披露类型和完整性）、industry_allocation_summary、"
                "bond_holdings_summary、asset_allocation_summary，并制定后续"
                "研究员必须遵守的 simulation_rules / simulation_constraints。"
                "基金模拟规则应明确股票池、权重/行业约束、回看窗口和数据时点限制。"
            )
        if snapshot is None or output is None:
            self._begin(run, "data_snapshot")
            if snapshot is None:
                snapshot = self.data_provider.build_snapshot(run.request)
                if snapshot.as_of != run.request.as_of or snapshot.task_mode != run.request.task_mode:
                    raise StageBlocked("数据提供器返回的快照与任务时点或模式不一致")
                if (
                    run.request.task_mode == "portfolio_build"
                    and snapshot.user_universe
                    and not run.request.universe
                ):
                    run.request = run.request.model_copy(
                        update={"universe": list(snapshot.user_universe)}
                    )
                self.store.save_snapshot(run.run_id, snapshot)
                run.snapshot_id = snapshot.snapshot_id
                self.store.save_run(run)
            if output is None:
                output = self._call(
                    run=run,
                    agent="data_researcher",
                    stage="snapshot",
                    output_model=DataResearcherOutput,
                    sections={
                        "USER_REQUEST_OR_TASK_BRIEF": {
                            "request": run.request,
                            "director_intake": intake,
                        },
                        "PARSED_INTENT": run.parsed_intent,
                        "DATA_SNAPSHOT": self._portfolio_snapshot_summary(snapshot),
                        "TOOL_RESULTS": {
                            "snapshot": self._portfolio_snapshot_summary(snapshot)
                        },
                        "SIMULATION_DEFAULTS": {
                            "lookback_trading_days": run.request.lookback_trading_days,
                            "anchor_daily_mse_threshold": self.anchor_daily_mse_threshold,
                            "anchor_total_return_gap_threshold": self.anchor_total_return_gap_threshold,
                            "simulation_daily_mse_threshold": self.simulation_daily_mse_threshold,
                            "max_single_stock_weight": self.simulation_max_stock_weight,
                            "note": (
                                "可在 simulation_constraints 中使用同名键确认或调整；"
                                "不设置时采用这些默认值，超过安全范围的数值会被忽略。"
                            ),
                        },
                    },
                    instruction=snapshot_instruction,
                    snapshot_id=snapshot.snapshot_id,
                )
            self._finish(run, "data_snapshot")
        self._require_ok(output)
        if not output.eligible or not snapshot.quality.eligible:
            raise StageBlocked("数据快照不可用：" + "；".join(snapshot.quality.blockers or output.blockers))
        if output.data_snapshot_id != snapshot.snapshot_id:
            raise StageBlocked("数据研究员返回了不同的快照 ID")
        return snapshot, output

    def _ensure_brief(
        self,
        run: ResearchRun,
        snapshot: Snapshot,
        data_output: DataResearcherOutput,
    ) -> TaskBrief:
        output = self._audit_output(run.run_id, "research_director", "brief", ResearchDirectorOutput)
        if output is None:
            self._begin(run, "brief")
            output = self._call(
                run=run,
                agent="research_director",
                stage="brief",
                output_model=ResearchDirectorOutput,
                sections={
                    "USER_REQUEST": run.request,
                    "DATA_SNAPSHOT": self._portfolio_snapshot_summary(snapshot),
                    "DATA_RESEARCHER_OUTPUT": data_output,
                },
                instruction="基于合格快照发布最终 task_brief 和固定 scorecard。",
                snapshot_id=snapshot.snapshot_id,
            )
            self._finish(run, "brief")
        self._require_ok(output)
        if output.task_brief is None or output.scorecard is None:
            raise StageBlocked("研究总监 brief 缺少 task_brief 或 scorecard")
        if output.task_brief.data_snapshot_id != snapshot.snapshot_id:
            raise StageBlocked("task_brief 的快照 ID 与真实快照不一致")
        run.task_brief = output.task_brief
        run.scorecard = output.scorecard
        self.store.save_run(run)
        return output.task_brief

    def _ensure_independent(
        self,
        run: ResearchRun,
        brief: TaskBrief,
        snapshot: Snapshot,
    ) -> dict[str, list[PortfolioCandidate]]:
        outputs = {
            agent: self._audit_output(run.run_id, agent, "independent", PortfolioResearcherOutput)
            for agent in RESEARCHERS
        }
        for agent, output in outputs.items():
            if output is not None and not self._usable_proposal_output(brief, output):
                # 旧运行可能保存了在新约束校验下不合格（如股票/代理代码重复）的提案，
                # 重新进入该阶段并注入当前候选工具结果，避免恢复时继续复用坏数据。
                outputs[agent] = None
        if any(output is None for output in outputs.values()):
            self._begin(run, "independent")
            pending = [
                agent for agent, existing in outputs.items() if existing is None
            ]
            tool_results = {
                agent: self._candidate_tool_results(agent, brief, snapshot, run.run_id)
                for agent in pending
            }

            def invoke(agent: str) -> PortfolioResearcherOutput:
                return self._call(
                    run=run,
                    agent=agent,
                    stage="independent",
                    output_model=PortfolioResearcherOutput,
                    sections={
                        "TOOL_RESULTS": tool_results[agent],
                        "TASK_BRIEF": brief,
                        "DATA_SNAPSHOT": self._portfolio_snapshot_summary(snapshot),
                        "SCORECARD": run.scorecard,
                    },
                    instruction=(
                        "优先使用 TOOL_RESULTS.candidate_pool 中运行时已构建并在 Python "
                        "沙盒中评估的候选，按 allowed_candidate_count 选择并输出；"
                        "如需在角色职责内调整方案，可基于 DATA_SNAPSHOT 摘要提出，"
                        "但不得伪造或手算指标，运行时会对提交候选重新校验约束并重算 metrics；"
                        "不得查看或推测其他组合研究员的方案。"
                    ),
                    snapshot_id=snapshot.snapshot_id,
                )

            with ThreadPoolExecutor(max_workers=3, thread_name_prefix="independent") as executor:
                futures = {
                    agent: executor.submit(invoke, agent)
                    for agent, existing in outputs.items()
                    if existing is None
                }
                for agent, future in futures.items():
                    outputs[agent] = future.result()
            self._finish(run, "independent")
        result: dict[str, list[PortfolioCandidate]] = {}
        for agent, output in outputs.items():
            if output is None:
                raise StageBlocked(f"{agent} 缺少 independent 输出")
            self._require_ok(output)
            result[agent] = self._persist_proposals(run, brief, snapshot, agent, output.proposals)
        return result

    def _ensure_committee(
        self,
        run: ResearchRun,
        brief: TaskBrief,
        snapshot: Snapshot,
        initial: dict[str, list[PortfolioCandidate]],
    ) -> ResearchDirectorOutput:
        output = self._audit_output(run.run_id, "research_director", "committee", ResearchDirectorOutput)
        if output is None:
            proposals = [item for values in initial.values() for item in values]
            self._begin(run, "committee")
            output = self._call(
                run=run,
                agent="research_director",
                stage="committee",
                output_model=ResearchDirectorOutput,
                sections={
                    "TASK_BRIEF": brief,
                    "SCORECARD": run.scorecard,
                    "PROPOSALS": proposals,
                    "DATA_QUALITY": snapshot.quality,
                },
                instruction="检查三名研究员候选的有效性与约束，安排质询；此阶段不做最终选择。",
                snapshot_id=snapshot.snapshot_id,
            )
            self._finish(run, "committee")
        self._require_ok(output)
        return output

    def _ensure_critiques(
        self,
        run: ResearchRun,
        brief: TaskBrief,
        initial: dict[str, list[PortfolioCandidate]],
    ) -> list[PortfolioResearcherOutput]:
        outputs: dict[str, PortfolioResearcherOutput | None] = {
            agent: self._audit_output(run.run_id, agent, "critique", PortfolioResearcherOutput)
            for agent in RESEARCHERS
        }
        if any(output is None for output in outputs.values()):
            self._begin(run, "critique")
            for agent in RESEARCHERS:
                if outputs[agent] is not None:
                    continue
                anonymous = []
                for owner, candidates in initial.items():
                    if owner == agent:
                        continue
                    for candidate in candidates:
                        anonymous.append(
                            candidate.model_copy(update={"owner": "", "run_id": ""})
                        )
                outputs[agent] = self._call(
                    run=run,
                    agent=agent,
                    stage="critique",
                    output_model=PortfolioResearcherOutput,
                    sections={
                        "TASK_BRIEF": brief,
                        "SCORECARD": run.scorecard,
                        "YOUR_PREVIOUS_PROPOSALS": initial[agent],
                        "ANONYMIZED_CANDIDATES": anonymous,
                    },
                    instruction="仅质询匿名候选；不提交或修改候选，不推测作者。",
                    snapshot_id=brief.data_snapshot_id,
                )
            self._finish(run, "critique")
        result = []
        for agent in RESEARCHERS:
            output = outputs[agent]
            if output is None:
                raise StageBlocked(f"{agent} 缺少 critique 输出")
            self._require_ok(output)
            if output.proposals:
                raise StageBlocked(f"{agent} 在 critique 阶段违规修改候选")
            result.append(output)
        return result

    def _ensure_revisions(
        self,
        run: ResearchRun,
        brief: TaskBrief,
        initial: dict[str, list[PortfolioCandidate]],
        critiques: list[PortfolioResearcherOutput],
    ) -> dict[str, list[PortfolioCandidate]]:
        snapshot = self.store.get_snapshot(brief.data_snapshot_id)
        outputs: dict[str, PortfolioResearcherOutput | None] = {
            agent: self._audit_output(run.run_id, agent, "revision", PortfolioResearcherOutput)
            for agent in RESEARCHERS
        }
        for agent, output in outputs.items():
            if output is not None and not self._usable_proposal_output(brief, output):
                outputs[agent] = None
        if any(output is None for output in outputs.values()):
            self._begin(run, "revision")
            pending = [
                agent for agent, existing in outputs.items() if existing is None
            ]
            tool_results = {
                agent: self._candidate_tool_results(agent, brief, snapshot, run.run_id)
                for agent in pending
            }
            all_critiques = [item for output in critiques for item in output.critiques]
            for agent in RESEARCHERS:
                if outputs[agent] is not None:
                    continue
                own_ids = {item.candidate_id for item in initial[agent]}
                relevant = [item for item in all_critiques if item.target_candidate_id in own_ids]
                outputs[agent] = self._call(
                    run=run,
                    agent=agent,
                    stage="revision",
                    output_model=PortfolioResearcherOutput,
                    sections={
                        "TOOL_RESULTS": tool_results[agent],
                        "TASK_BRIEF": brief,
                        "SCORECARD": run.scorecard,
                        "DATA_SNAPSHOT": self._portfolio_snapshot_summary(snapshot),
                        "YOUR_PREVIOUS_PROPOSALS": initial[agent],
                        "CRITIQUES": relevant,
                    },
                    instruction=(
                        "逐条回应质询并输出最终候选；优先从 TOOL_RESULTS.candidate_pool "
                        "选择或保留原候选，也可在角色职责内基于数据摘要调整方案，但不得"
                        "伪造指标，运行时将重新校验约束并重算 metrics。"
                    ),
                    snapshot_id=brief.data_snapshot_id,
                )
            self._finish(run, "revision")
        final: dict[str, list[PortfolioCandidate]] = {}
        for agent in RESEARCHERS:
            output = outputs[agent]
            if output is None:
                raise StageBlocked(f"{agent} 缺少 revision 输出")
            self._require_ok(output)
            final[agent] = self._persist_proposals(run, brief, snapshot, agent, output.proposals)
        flattened = [item for values in final.values() for item in values]
        ids = [item.candidate_id for item in flattened]
        if len(ids) != len(set(ids)):
            raise StageBlocked("最终候选 ID 在不同研究员之间重复")
        return final

    def _ensure_votes(
        self,
        run: ResearchRun,
        brief: TaskBrief,
        final: dict[str, list[PortfolioCandidate]],
    ) -> list[PortfolioResearcherOutput]:
        candidates = [item for values in final.values() for item in values]
        expected = {item.candidate_id for item in candidates}
        outputs: dict[str, PortfolioResearcherOutput | None] = {
            agent: self._audit_output(run.run_id, agent, "vote", PortfolioResearcherOutput)
            for agent in RESEARCHERS
        }
        if any(output is None for output in outputs.values()):
            self._begin(run, "vote")
            for agent in RESEARCHERS:
                if outputs[agent] is not None:
                    continue
                outputs[agent] = self._call(
                    run=run,
                    agent=agent,
                    stage="vote",
                    output_model=PortfolioResearcherOutput,
                    sections={
                        "TASK_BRIEF": brief,
                        "SCORECARD": run.scorecard,
                        "FINAL_CANDIDATES": candidates,
                        "VOTING_RULES": {"full_ranking": True, "future_data_forbidden": True},
                    },
                    instruction="按固定评分表对全部最终候选完整排序，不修改候选。",
                    snapshot_id=brief.data_snapshot_id,
                )
            self._finish(run, "vote")
        result = []
        for agent in RESEARCHERS:
            output = outputs[agent]
            if output is None:
                raise StageBlocked(f"{agent} 缺少 vote 输出")
            self._require_ok(output)
            if output.vote is None or set(output.vote.ranking) != expected or len(output.vote.ranking) != len(expected):
                raise StageBlocked(f"{agent} 未给出全部最终候选的有效排序")
            if output.proposals:
                raise StageBlocked(f"{agent} 在 vote 阶段违规修改候选")
            result.append(output)
        return result

    def _ensure_pre_selection(
        self,
        run: ResearchRun,
        brief: TaskBrief,
        snapshot: Snapshot,
        final: dict[str, list[PortfolioCandidate]],
        critiques: list[PortfolioResearcherOutput],
        votes: list[PortfolioResearcherOutput],
    ) -> RiskReview:
        output = self._audit_output(run.run_id, "risk_researcher", "pre_selection", RiskResearcherOutput)
        candidates = [item for values in final.values() for item in values]
        if output is None:
            self._begin(run, "pre_selection")
            output = self._call(
                run=run,
                agent="risk_researcher",
                stage="pre_selection",
                output_model=RiskResearcherOutput,
                sections={
                    "TASK_BRIEF": brief,
                    "DATA_QUALITY": snapshot.quality,
                    "FINAL_CANDIDATES": candidates,
                    "DISCUSSION_SUMMARY": {"critiques": critiques, "votes": votes},
                    "RISK_SCOPE": "pre_selection",
                    "TOOL_RESULTS": {
                        "tool": "runtime_quant_sandbox",
                        "candidate_metrics": [
                            {
                                "candidate_id": item.candidate_id,
                                "metrics": (
                                    item.metrics.model_dump(mode="json")
                                    if item.metrics is not None
                                    else None
                                ),
                                "constraints_check": item.constraints_check,
                            }
                            for item in candidates
                        ],
                        "data_quality": snapshot.quality,
                        "note": (
                            "候选指标与约束检查已由运行时沙箱确定性计算；本轮不提供额外"
                            "原生工具调用，请直接基于这些工具结果独立审查，无法额外复核"
                            "的事项写入 limitations，不要因此阻断。"
                        ),
                    },
                },
                instruction=(
                    "逐候选独立审查时点、约束、运行时指标和稳健性，给出明确结论；"
                    "不得只采信候选自述，但本轮的独立复核依据就是 TOOL_RESULTS 与 "
                    "FINAL_CANDIDATES 中的沙盒计算结果，无法额外复核的事项写入 limitations。"
                ),
                snapshot_id=snapshot.snapshot_id,
            )
            self._finish(run, "pre_selection")
        self._require_ok(output)
        expected = {item.candidate_id for item in candidates}
        reviewed = {item.candidate_id for item in output.candidate_reviews}
        if reviewed != expected:
            raise StageBlocked("风控未逐一覆盖最终候选")
        review = output.to_review(run.run_id)
        review.review_id = f"RISK-{run.run_id}-PRE-SELECTION"
        self.store.save_risk_review(review)
        if review.overall_verdict == "reject":
            raise StageBlocked("风控整体拒绝，禁止进入冻结")
        return review

    def _ensure_decision(
        self,
        run: ResearchRun,
        brief: TaskBrief,
        final: dict[str, list[PortfolioCandidate]],
        critiques: list[PortfolioResearcherOutput],
        votes: list[PortfolioResearcherOutput],
        risk: RiskReview,
    ) -> DirectorDecision:
        output = self._audit_output(run.run_id, "research_director", "decision", ResearchDirectorOutput)
        candidates = [item for values in final.values() for item in values]
        if output is None:
            self._begin(run, "decision")
            output = self._call(
                run=run,
                agent="research_director",
                stage="decision",
                output_model=ResearchDirectorOutput,
                sections={
                    "TASK_BRIEF": brief,
                    "SCORECARD": run.scorecard,
                    "FINAL_CANDIDATES": candidates,
                    "DISCUSSION_AND_VOTES": {"critiques": critiques, "votes": votes},
                    "RISK_REVIEW": risk,
                },
                instruction="依据固定评分表和风控结论选优；只能选择获批候选并明确 freeze。",
                snapshot_id=brief.data_snapshot_id,
            )
            self._finish(run, "decision")
        self._require_ok(output)
        decision = output.decision
        if decision is None or not decision.freeze or not decision.selected_candidate_id:
            raise StageBlocked("研究总监未批准冻结或未选择候选")
        by_id = {item.candidate_id: item for item in candidates}
        selected = by_id.get(decision.selected_candidate_id)
        if selected is None:
            raise StageBlocked("研究总监选择了不存在的最终候选")
        verdicts = {item.candidate_id: item.verdict for item in risk.candidate_reviews}
        if verdicts.get(selected.candidate_id) not in {"approve", "approve_with_conditions"}:
            raise StageBlocked("研究总监选择了风控未批准的候选")
        if decision.selected_owner != selected.owner:
            raise StageBlocked("研究总监返回的候选负责人不正确")
        run.selected_candidate_id = selected.candidate_id
        self.store.save_run(run)
        return decision

    def _ensure_freeze(
        self,
        run: ResearchRun,
        snapshot: Snapshot,
        final: dict[str, list[PortfolioCandidate]],
        decision: DirectorDecision,
    ) -> PortfolioVersion:
        candidates = [item for values in final.values() for item in values]
        selected = next(item for item in candidates if item.candidate_id == decision.selected_candidate_id)
        self._begin(run, "ledger_freeze")
        versions = self.store.list_versions(run.run_id)
        if run.version_id:
            version = self.store.get_version(run.version_id)
        elif versions:
            version = sorted(versions, key=lambda item: item.frozen_at)[-1]
        else:
            version = self.ledger.freeze(
                run.run_id,
                snapshot,
                selected,
                run.request.initial_capital,
            )
            self.store.save_version(version)
        if version.run_id != run.run_id or version.candidate_id != selected.candidate_id:
            raise StageBlocked("已持久化冻结版本与当前选择不一致")
        run.version_id = version.version_id
        self.store.save_run(run)
        self._finish(run, "ledger_freeze", {"version_id": version.version_id})
        return version

    def _ensure_full_report(
        self,
        run: ResearchRun,
        brief: TaskBrief,
        snapshot: Snapshot,
        final: dict[str, list[PortfolioCandidate]],
        critiques: list[PortfolioResearcherOutput],
        votes: list[PortfolioResearcherOutput],
        risk: RiskReview,
        decision: DirectorDecision,
        version: PortfolioVersion,
    ) -> None:
        if any(item.report_type == "full_report" for item in self.store.list_reports(run.run_id)):
            return
        candidates = [item for values in final.values() for item in values]
        self._begin(run, "full_report")
        output = self._call(
            run=run,
            agent="report_editor",
            stage="full_report",
            output_model=ReportEditorOutput,
            sections={
                "TASK_BRIEF": brief,
                "FINAL_DECISION": decision,
                "CANDIDATES_AND_SCORES": candidates,
                "DISCUSSION_SUMMARY": {"critiques": critiques, "votes": votes},
                "RISK_REVIEW": risk,
                "PAPER_AND_MONITORING": {
                    "version": version,
                    "ledger_entries": self.store.list_ledger(version.version_id),
                    "monitoring": [],
                },
                "DATA_QUALITY": snapshot.quality,
            },
            instruction="整理已冻结研究和证据；不得新增数值或把影子组合描述为真实持仓。",
            snapshot_id=snapshot.snapshot_id,
        )
        self._require_ok(output)
        if output.report_type != "full_report":
            raise StageBlocked("报告编辑员返回了错误的报告类型")
        artifact = self.report_writer.write(
            run.run_id,
            "full_report",
            output.title,
            output.markdown,
            self.report_dir / run.run_id,
        )
        self.store.save_report(artifact)
        self._finish(run, "full_report", {"report_id": artifact.report_id})

    def _persist_proposals(
        self,
        run: ResearchRun,
        brief: TaskBrief,
        snapshot: Snapshot,
        owner: str,
        proposals: list[PortfolioCandidate],
    ) -> list[PortfolioCandidate]:
        if not 1 <= len(proposals) <= brief.candidate_count_per_agent:
            raise StageBlocked(f"{owner} 必须提交 1–{brief.candidate_count_per_agent} 个最终候选")
        result = []
        for proposal in proposals:
            candidate = proposal.model_copy(deep=True)
            candidate.run_id = run.run_id
            candidate.owner = owner
            candidate.metrics = None
            violations = self._constraint_violations(brief, candidate)
            candidate.constraints_check = {"passed": not violations, "violations": violations}
            if violations:
                raise StageBlocked(f"候选 {candidate.candidate_id} 约束失败：{'；'.join(violations)}")
            metrics = self.quant_engine.evaluate_candidate(snapshot, candidate)
            candidate.metrics = PortfolioMetrics.model_validate(metrics)
            if candidate.metrics is None:
                raise StageBlocked(f"候选 {candidate.candidate_id} 缺少运行时指标")
            self.store.save_candidate(run.run_id, candidate)
            result.append(candidate)
        return result

    def _candidate_tool_results(
        self,
        agent: str,
        brief: TaskBrief,
        snapshot: Snapshot,
        run_id: str,
    ) -> dict[str, Any]:
        result = build_candidate_tool_result(
            agent,
            brief,
            snapshot,
            self.quant_engine,
            run_id=run_id,
        )
        if not result.get("ok"):
            raise StageBlocked(
                f"{agent} 候选构建/评估工具失败："
                + str(result.get("error") or "未返回可用候选")
            )
        return result

    @staticmethod
    def _portfolio_snapshot_summary(snapshot: Snapshot) -> dict[str, Any]:
        bars_by_symbol: dict[str, list[Any]] = {}
        for bar in snapshot.stock_prices:
            bars_by_symbol.setdefault(bar.symbol, []).append(bar)
        compact_prices: list[dict[str, Any]] = []
        for symbol in sorted(bars_by_symbol):
            bars = sorted(bars_by_symbol[symbol], key=lambda item: item.trade_date)
            compact_prices.append(bars[0].model_dump(mode="json"))
            if len(bars) > 1:
                compact_prices.append(bars[-1].model_dump(mode="json"))
        nav_items = sorted(snapshot.fund_nav, key=lambda item: item.nav_date)
        nav_summary: dict[str, Any] | None = None
        if nav_items:
            nav_summary = {
                "count": len(nav_items),
                "first": nav_items[0].model_dump(mode="json"),
                "last": nav_items[-1].model_dump(mode="json"),
            }
        return {
            "snapshot_id": snapshot.snapshot_id,
            "task_mode": snapshot.task_mode,
            "target_fund_code": snapshot.target_fund_code,
            "target_fund_name": snapshot.target_fund_name,
            "reference_fund_code": snapshot.reference_fund_code,
            "reference_fund_name": snapshot.reference_fund_name,
            "user_universe": list(snapshot.user_universe),
            "as_of": snapshot.as_of.isoformat(),
            "fit_window": snapshot.fit_window.model_dump(mode="json"),
            "validation_window": snapshot.validation_window.model_dump(mode="json"),
            "lookback_window": (
                snapshot.lookback_window.model_dump(mode="json")
                if snapshot.lookback_window is not None
                else None
            ),
            "source": snapshot.source,
            "quality": snapshot.quality.model_dump(mode="json"),
            "fund_type": snapshot.fund_type,
            "fund_benchmark": snapshot.fund_benchmark,
            "investment_strategy": snapshot.investment_strategy,
            "investment_objective": snapshot.investment_objective,
            "benchmark_index": {
                "code": snapshot.benchmark_index_code,
                "name": snapshot.benchmark_index_name,
                "is_default": snapshot.benchmark_index_is_default,
                "source": snapshot.benchmark_index_source,
                "reason": snapshot.benchmark_index_reason,
                "observation_count": len(snapshot.benchmark_index_prices),
                "first": (
                    snapshot.benchmark_index_prices[0].model_dump(mode="json")
                    if snapshot.benchmark_index_prices
                    else None
                ),
                "last": (
                    snapshot.benchmark_index_prices[-1].model_dump(mode="json")
                    if snapshot.benchmark_index_prices
                    else None
                ),
            },
            "complete_report_kind": snapshot.complete_report_kind,
            "complete_report_id": snapshot.complete_report_id,
            "complete_report_availability_date": (
                snapshot.complete_report_availability_date.isoformat()
                if snapshot.complete_report_availability_date
                else None
            ),
            "latest_quarterly_report_id": snapshot.latest_quarterly_report_id,
            "holdings": [
                holding.model_dump(mode="json") for holding in snapshot.holdings
            ],
            "latest_quarterly_holdings": [
                holding.model_dump(mode="json")
                for holding in snapshot.latest_quarterly_holdings
            ],
            "industry_allocation": [
                item.model_dump(mode="json")
                for item in snapshot.industry_allocation
            ],
            "bond_holdings": [
                item.model_dump(mode="json") for item in snapshot.bond_holdings
            ],
            "asset_allocation": [
                item.model_dump(mode="json")
                for item in snapshot.asset_allocation
            ],
            "stock_industries": dict(snapshot.stock_industries),
            "stock_metadata": dict(snapshot.stock_metadata),
            "additional_data_sections": {
                key: {
                    "kind": type(value).__name__,
                    "size": len(value) if hasattr(value, "__len__") else None,
                }
                for key, value in (snapshot.additional_data or {}).items()
                if key != "ask_history"
            },
            "ask_history_count": len(
                (snapshot.additional_data or {}).get("ask_history", [])
            ),
            "price_bar_count": len(snapshot.stock_prices),
            "fund_nav_count": len(snapshot.fund_nav),
            # 只保留每个标的的窗口首末行情；完整序列已用于沙盒指标计算。
            "stock_prices": compact_prices,
            "fund_nav_summary": nav_summary,
            "data_note": (
                "stock_prices 仅列出每个标的在窗口内的首末两条前复权行情，"
                "用于控制提示词长度；完整行情和净值已用于 TOOL_RESULTS 中的沙盒评估。"
            ),
        }

    def _usable_proposal_output(
        self,
        brief: TaskBrief,
        output: PortfolioResearcherOutput,
    ) -> bool:
        if not 1 <= len(output.proposals) <= brief.candidate_count_per_agent:
            return False
        return all(
            not constraint_violations(brief, proposal)
            for proposal in output.proposals
        )

    @staticmethod
    def _constraint_violations(brief: TaskBrief, candidate: PortfolioCandidate) -> list[str]:
        return constraint_violations(brief, candidate)

    def _daily_refresh(
        self,
        run: ResearchRun,
        version: PortfolioVersion,
        monitor_date: date,
    ) -> None:
        self._begin(run, "daily_refresh")
        prices, fund_nav = self.data_provider.get_monitor_data(version, monitor_date)
        output = self._call(
            run=run,
            agent="data_researcher",
            stage="daily_refresh",
            output_model=DataResearcherOutput,
            sections={
                "FROZEN_VERSION": version,
                "MONITORING_REQUIREMENTS": {"monitor_date": monitor_date},
                "TOOL_RESULTS": {
                    "version_id": version.version_id,
                    "monitor_date": monitor_date,
                    "prices": prices,
                    "fund_nav": fund_nav,
                },
            },
            instruction="检查当日行情与净值是否真实更新；缺失时明确 needs_more_data，不得补数。",
            snapshot_id=version.snapshot_id,
            as_of=monitor_date,
        )
        self._finish(run, "daily_refresh")
        self._require_ok(output)
        if not output.eligible:
            raise StageBlocked("日频数据未通过质量检查")

    def _deterministic_monitor(
        self,
        run: ResearchRun,
        version: PortfolioVersion,
        monitor_date: date,
    ) -> DailyMonitorMetrics:
        prices, fund_nav = self.data_provider.get_monitor_data(version, monitor_date)
        previous_items = [
            item for item in self.store.list_monitor_runs(version.version_id) if item.monitor_date < monitor_date
        ]
        previous = max(previous_items, key=lambda item: item.monitor_date, default=None)
        self._begin(run, "deterministic_monitor")
        metrics = self.quant_engine.calculate_daily_residual(
            version,
            prices,
            fund_nav,
            previous=previous,
            monitor_date=monitor_date,
        )
        metrics = DailyMonitorMetrics.model_validate(metrics)
        if metrics.version_id != version.version_id or metrics.monitor_date != monitor_date:
            raise ValueError("确定性监测工具返回了错误版本或日期")
        self.store.save_monitor(metrics)
        self._finish(run, "deterministic_monitor", {"monitor_id": metrics.monitor_id})
        return metrics

    def _daily_risk(
        self,
        run: ResearchRun,
        version: PortfolioVersion,
        metrics: DailyMonitorMetrics,
    ) -> RiskReview:
        output = self._audit_output(
            run.run_id,
            "risk_researcher",
            "monitor_review",
            RiskResearcherOutput,
            marker=metrics.monitor_id,
        )
        if output is None:
            self._begin(run, "monitor_review")
            output = self._call(
                run=run,
                agent="risk_researcher",
                stage="monitor_review",
                output_model=RiskResearcherOutput,
                sections={
                    "MONITOR_SUMMARY": metrics,
                    "CALIBRATION_AND_THRESHOLDS": {
                        "residual_threshold": version.residual_threshold,
                        "cumulative_threshold": version.cumulative_threshold,
                    },
                    "RISK_SCOPE": "monitor_review",
                },
                instruction="复核确定性监测与数据质量，给出 normal/watch/escalate/block_alert。",
                snapshot_id=version.snapshot_id,
                as_of=metrics.monitor_date,
            )
            self._finish(run, "monitor_review", {"monitor_id": metrics.monitor_id})
        self._require_ok(output)
        review = output.to_review(run.run_id)
        review.review_id = f"RISK-{metrics.monitor_id}-MONITOR"
        self.store.save_risk_review(review)
        return review

    def _daily_director(
        self,
        run: ResearchRun,
        version: PortfolioVersion,
        metrics: DailyMonitorMetrics,
        risk: RiskReview,
    ) -> ResearchDirectorOutput:
        output = self._audit_output(
            run.run_id,
            "research_director",
            "monitor_review",
            ResearchDirectorOutput,
            marker=metrics.monitor_id,
        )
        if output is None:
            self._begin(run, "director_monitor_review")
            output = self._call(
                run=run,
                agent="research_director",
                stage="monitor_review",
                output_model=ResearchDirectorOutput,
                sections={"MONITOR_SUMMARY": metrics, "RISK_MONITOR_REVIEW": risk},
                instruction="依据监测和风控选择后续动作，不得日频调仓或把残差当成调仓证明。",
                snapshot_id=version.snapshot_id,
                as_of=metrics.monitor_date,
            )
            self._finish(run, "director_monitor_review", {"monitor_id": metrics.monitor_id})
        self._require_ok(output)
        if output.monitor_review is None:
            raise StageBlocked("研究总监监测复核缺少动作")
        return output

    def _daily_report(
        self,
        run: ResearchRun,
        version: PortfolioVersion,
        metrics: DailyMonitorMetrics,
        risk: RiskReview,
        director: ResearchDirectorOutput,
    ) -> None:
        existing = [
            item
            for item in self.store.list_reports(run.run_id)
            if item.report_type == "daily_brief"
            and (metrics.monitor_id in item.markdown or metrics.monitor_date.isoformat() in item.title)
        ]
        if existing:
            return
        self._begin(run, "daily_brief")
        output = self._call(
            run=run,
            agent="report_editor",
            stage="daily_brief",
            output_model=ReportEditorOutput,
            sections={
                "MONITOR_SUMMARY": metrics,
                "RISK_MONITOR_REVIEW": risk,
                "DIRECTOR_MONITOR_REVIEW": director,
            },
            instruction="仅复述真实日频数值、风控和总监动作，写明残差解释边界。",
            snapshot_id=version.snapshot_id,
            as_of=metrics.monitor_date,
        )
        self._require_ok(output)
        if output.report_type != "daily_brief":
            raise StageBlocked("报告编辑员返回了错误的日报类型")
        artifact = self.report_writer.write(
            run.run_id,
            "daily_brief",
            output.title,
            output.markdown,
            self.report_dir / run.run_id,
        )
        self.store.save_report(artifact)
        self._finish(run, "daily_brief", {"report_id": artifact.report_id})

    def _call(
        self,
        *,
        run: ResearchRun,
        agent: str,
        stage: str,
        output_model: type[OutputT],
        sections: dict[str, Any],
        instruction: str,
        snapshot_id: str | None,
        as_of: date | None = None,
    ) -> OutputT:
        started = utc_now()
        with self._audit_lock:
            attempt = 1 + sum(
                item.agent == agent and item.stage == stage
                for item in self.store.list_audits(run.run_id)
            )
        user_prompt = self.prompts.user_prompt(
            run_id=run.run_id,
            as_of=(as_of or run.request.as_of).isoformat(),
            task_mode=run.request.task_mode,
            data_snapshot_id=snapshot_id,
            sections=sections,
            instruction=instruction,
        )
        try:
            output = self.llm.call_json(
                run_id=run.run_id,
                agent=agent,
                stage=stage,
                system_prompt=self.prompts.system_prompt(agent),
                user_prompt=user_prompt,
                output_model=output_model,
            )
            validated = output_model.model_validate(output)
        except BranchBlockedError as exc:
            raise StageBlocked(str(exc)) from exc
        except Exception as exc:
            with self._audit_lock:
                self.store.save_audit(
                    RunAuditLog(
                        run_id=run.run_id,
                        agent=agent,
                        stage=stage,
                        attempt=attempt,
                        raw_output="",
                        validation_errors=[f"{exc.__class__.__name__}: {exc}"],
                        status="failed",
                        started_at=started,
                        finished_at=utc_now(),
                    )
                )
            raise
        with self._audit_lock:
            self.store.save_audit(
                RunAuditLog(
                    run_id=run.run_id,
                    agent=agent,
                    stage=stage,
                    attempt=attempt,
                    raw_output=validated.model_dump_json(),
                    parsed_result=validated.model_dump(mode="json"),
                    status="ok",
                    started_at=started,
                    finished_at=utc_now(),
                )
            )
        return validated

    def _audit_output(
        self,
        run_id: str,
        agent: str,
        stage: str,
        model: type[OutputT],
        marker: str | None = None,
    ) -> OutputT | None:
        audits = [
            item
            for item in self.store.list_audits(run_id)
            if item.agent == agent
            and item.stage == stage
            and item.status == "ok"
            and item.parsed_result
            and item.parsed_result.get("status") == "ok"
        ]
        for audit in reversed(audits):
            if marker is not None and marker not in json.dumps(audit.parsed_result, ensure_ascii=False):
                continue
            return model.model_validate(audit.parsed_result)
        return None

    def _saved_monitor(self, version_id: str, monitor_date: date) -> DailyMonitorMetrics | None:
        return next(
            (
                item
                for item in self.store.list_monitor_runs(version_id)
                if item.monitor_date == monitor_date
            ),
            None,
        )

    def _begin(self, run: ResearchRun, stage: str) -> None:
        run.status = "running"
        run.current_stage = stage
        run.error = None
        self.store.save_run(run)
        self.store.append_event(WorkflowEvent(run_id=run.run_id, stage=stage, status="running"))

    def _finish(self, run: ResearchRun, stage: str, payload: dict[str, Any] | None = None) -> None:
        run.status = "running"
        run.current_stage = stage
        self.store.save_run(run)
        self.store.append_event(
            WorkflowEvent(run_id=run.run_id, stage=stage, status="ok", payload=payload or {})
        )

    @staticmethod
    def _require_ok(output: BaseModel) -> None:
        status = getattr(output, "status", None)
        if status != "ok":
            blockers = getattr(output, "blockers", [])
            agent = getattr(output, "agent", "agent")
            stage = getattr(output, "stage", "stage")
            detail = "；".join(blockers) or f"状态为 {status}"
            raise StageBlocked(f"{agent}/{stage} 未完成：{detail}")
