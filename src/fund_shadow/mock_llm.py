from __future__ import annotations

import json
import re
import threading
from collections import Counter
from typing import Any

from pydantic import BaseModel

from fund_shadow.schemas import (
    ParsedIntent,
    PortfolioCandidate,
    PortfolioMetrics,
    ResearchDirectorOutput,
    RiskResearcherOutput,
    Scorecard,
    TaskBrief,
    TaskRequest,
)
from fund_shadow.stock_selection import parse_intent_heuristic


class MockLLM:
    """仅使用提示词内真实输入构造确定性输出，供离线演示和测试使用。"""

    def __init__(self) -> None:
        self.calls: list[dict[str, str]] = []
        self._lock = threading.Lock()

    def call_json(
        self,
        *,
        run_id: str,
        agent: str,
        stage: str,
        system_prompt: str,
        user_prompt: str,
        output_model: type[BaseModel],
    ) -> BaseModel:
        with self._lock:
            self.calls.append({"run_id": run_id, "agent": agent, "stage": stage})
        if "# 共享系统规则" not in system_prompt:
            raise ValueError("MockLLM 要求共享契约与角色提示词同时注入")
        payload = self._dispatch(agent, stage, user_prompt)
        return output_model.model_validate(payload)

    def _dispatch(self, agent: str, stage: str, prompt: str) -> dict[str, Any]:
        if agent == "research_director":
            return self._director(stage, prompt)
        if agent == "data_researcher":
            return self._data_researcher(stage, prompt)
        if agent.startswith("portfolio_researcher_"):
            return self._portfolio_researcher(agent, stage, prompt)
        if agent == "quant_research_researcher":
            return self._quant_researcher(stage, prompt)
        if agent == "risk_researcher":
            return self._risk_researcher(stage, prompt)
        if agent == "report_editor":
            return self._report_editor(stage, prompt)
        raise ValueError(f"MockLLM 不支持角色: {agent}")

    @staticmethod
    def _section(prompt: str, tag: str) -> Any:
        match = re.search(rf"<{tag}>\s*(.*?)\s*</{tag}>", prompt, re.DOTALL)
        if match is None:
            raise ValueError(f"提示词缺少 {tag} JSON 区块")
        return json.loads(match.group(1))

    @staticmethod
    def _envelope(agent: str, stage: str, summary: str, refs: list[str] | None = None) -> dict[str, Any]:
        return {
            "agent": agent,
            "stage": stage,
            "status": "ok",
            "summary": summary,
            "evidence_refs": refs or [],
            "blockers": [],
            "limitations": ["仅用于离线测试；结论不构成投资建议。"],
        }

    @staticmethod
    def _scorecard() -> dict[str, Any]:
        return Scorecard(
            criteria=[
                {"name": "validation_fit", "weight": 0.35, "definition": "验证窗拟合质量"},
                {"name": "robustness", "weight": 0.25, "definition": "集中度、回撤与换手稳健性"},
                {
                    "name": "constraints_and_coverage",
                    "weight": 0.2,
                    "definition": "约束合规与数据覆盖度",
                },
                {
                    "name": "interpretability_and_style_consistency",
                    "weight": 0.2,
                    "definition": "可解释性与角色风格一致性",
                },
            ],
            tie_break="依次比较未解决高风险、披露偏离、候选简洁度与验证稳定性。",
        ).model_dump(mode="json")

    def _task_brief(self, request: TaskRequest, snapshot: dict[str, Any]) -> dict[str, Any]:
        holdings = snapshot["holdings"]
        universe = request.universe or [item["symbol"] for item in holdings]
        target_fund = None
        if request.task_mode == "fund_shadow":
            target_fund = {
                "code": request.target_fund_code,
                "name": snapshot.get("target_fund_name") or request.target_fund_name or request.target_fund_code,
                "share_class": None,
            }
        report_ids = sorted({item["report_id"] for item in holdings})
        return TaskBrief(
            task_mode=request.task_mode,
            target_fund=target_fund,
            universe=universe,
            strategy_template=request.strategy_template,
            anchor_report_id=report_ids[-1] if report_ids else None,
            data_snapshot_id=snapshot["snapshot_id"],
            as_of=request.as_of,
            fit_window=request.fit_window,
            validation_window=request.validation_window or request.fit_window,
            monitor_start=request.monitor_start or request.as_of,
            constraints={
                "max_stock_weight": request.max_stock_weight,
                "cash_range": list(request.cash_range),
            },
            proxy_policy="未披露部分保留为现金，不归一化披露持仓。",
            candidate_count_per_agent=1,
            required_outputs=["候选、运行时指标、证据、讨论、风控与报告"],
        ).model_dump(mode="json")

    def _director(self, stage: str, prompt: str) -> dict[str, Any]:
        result = self._envelope("research_director", stage, f"研究总监完成 {stage} 阶段。")
        result.update(
            {
                "task_brief": None,
                "scorecard": None,
                "parsed_intent": None,
                "discussion_questions": [],
                "decision": None,
                "monitor_review": None,
                "next_actions": [],
            }
        )
        if stage == "intake":
            request = self._section(prompt, "USER_REQUEST")
            if request.get("user_request_text"):
                result["parsed_intent"] = parse_intent_heuristic(
                    request["user_request_text"],
                    default_as_of=None,
                ).model_dump(mode="json")
            result["next_actions"] = ["data_snapshot"]
            return result
        if stage == "brief":
            request = TaskRequest.model_validate(self._section(prompt, "USER_REQUEST"))
            snapshot = self._section(prompt, "DATA_SNAPSHOT")
            data_output = self._section(prompt, "DATA_RESEARCHER_OUTPUT")
            refs = [snapshot["snapshot_id"]]
            if not data_output["eligible"] or not snapshot["quality"]["eligible"]:
                result.update(
                    status="blocked",
                    summary="数据快照不合格，不能发布研究简报。",
                    blockers=snapshot["quality"].get("blockers") or ["数据快照不合格"],
                    evidence_refs=refs,
                )
                return result
            result.update(
                task_brief=self._task_brief(request, snapshot),
                scorecard=self._scorecard(),
                evidence_refs=refs,
                next_actions=["independent"],
            )
            return result
        if stage == "committee":
            proposals = self._section(prompt, "PROPOSALS")
            owners = {item["owner"] for item in proposals}
            expected = {"portfolio_researcher_1", "portfolio_researcher_2", "portfolio_researcher_3"}
            if not expected.issubset(owners):
                result.update(status="blocked", blockers=["三名组合研究员未分别提交有效候选"])
                return result
            result["discussion_questions"] = [
                f"候选 {item['candidate_id']} 的验证表现和约束是否支持其构造假设？"
                for item in proposals
            ]
            result["next_actions"] = ["critique", "revision", "vote"]
            return result
        if stage == "decision":
            return self._director_decision(result, prompt)
        if stage == "monitor_review":
            risk = self._section(prompt, "RISK_MONITOR_REVIEW")
            monitor = self._section(prompt, "MONITOR_SUMMARY")
            actions = {
                "normal": "observe",
                "watch": "watch",
                "escalate": "convene_committee",
                "block_alert": "block_alert",
            }
            verdict = risk["monitor_assessment"]["verdict"]
            result["monitor_review"] = {
                "action": actions[verdict],
                "reason": f"依据确定性监测结果与风控 {verdict} 结论执行后续动作。",
                "evidence_refs": [monitor["monitor_id"]],
            }
            result["evidence_refs"] = [monitor["monitor_id"]]
            result["next_actions"] = ["daily_brief"]
            return result
        raise ValueError(f"研究总监阶段无效: {stage}")

    def _director_decision(self, result: dict[str, Any], prompt: str) -> dict[str, Any]:
        candidates = self._section(prompt, "FINAL_CANDIDATES")
        risk = self._section(prompt, "RISK_REVIEW")
        discussion = self._section(prompt, "DISCUSSION_AND_VOTES")
        verdicts = {item["candidate_id"]: item["verdict"] for item in risk["candidate_reviews"]}
        eligible = [
            item
            for item in candidates
            if verdicts.get(item["candidate_id"]) in {"approve", "approve_with_conditions"}
        ]
        votes = {
            item["agent"]: item["vote"]["preferred"]
            for item in discussion.get("votes", [])
            if item.get("vote")
        }
        result["decision"] = {
            "selected_candidate_id": None,
            "selected_owner": None,
            "scores": {item["candidate_id"]: self._scores(item) for item in candidates},
            "votes": votes,
            "dissent": [],
            "conditions": risk.get("conditions", []),
            "freeze": False,
        }
        result["evidence_refs"] = [item["candidate_id"] for item in candidates]
        if risk.get("overall_verdict") == "reject" or not eligible:
            result.update(status="blocked", summary="风控否决或没有可选择的候选。", blockers=["无风控批准的候选"])
            return result
        selected = sorted(eligible, key=self._candidate_sort_key)[0]
        preferred_counts = Counter(votes.values())
        if preferred_counts and preferred_counts.most_common(1)[0][0] != selected["candidate_id"]:
            result["decision"]["dissent"] = ["最终选择与多数票不同，依据固定评分表和运行时指标排序。"]
        result["decision"].update(
            selected_candidate_id=selected["candidate_id"],
            selected_owner=selected["owner"],
            freeze=True,
        )
        result["summary"] = f"选择候选 {selected['candidate_id']} 并批准运行时冻结。"
        return result

    @staticmethod
    def _candidate_sort_key(candidate: dict[str, Any]) -> tuple[float, float, float, str]:
        metrics = candidate.get("metrics") or {}
        infinite = float("inf")
        return (
            metrics.get("validation_rmse") if metrics.get("validation_rmse") is not None else infinite,
            metrics.get("tracking_error") if metrics.get("tracking_error") is not None else infinite,
            -(metrics.get("max_drawdown") if metrics.get("max_drawdown") is not None else 0.0),
            candidate["candidate_id"],
        )

    @staticmethod
    def _scores(candidate: dict[str, Any]) -> dict[str, float]:
        metrics = candidate.get("metrics") or {}
        validation = metrics.get("validation_rmse")
        drawdown = metrics.get("max_drawdown")
        coverage = metrics.get("coverage")
        passed = bool((candidate.get("constraints_check") or {}).get("passed"))
        return {
            "validation_fit": max(0.0, min(100.0, 100.0 - 1000.0 * validation)) if validation is not None else 0.0,
            "robustness": max(0.0, min(100.0, 100.0 + 100.0 * drawdown)) if drawdown is not None else 0.0,
            "constraints_and_coverage": (100.0 if passed else 0.0) * (coverage if coverage is not None else 0.0),
            "interpretability_and_style_consistency": 100.0 if candidate.get("evidence_refs") else 0.0,
        }

    def _data_researcher(self, stage: str, prompt: str) -> dict[str, Any]:
        if stage == "snapshot":
            snapshot = self._section(prompt, "DATA_SNAPSHOT")
            quality = snapshot["quality"]
            eligible = bool(quality["eligible"])
            holdings = snapshot.get("holdings", [])
            first_holding = holdings[0] if holdings else {}
            task_mode = snapshot.get("task_mode")
            reference_fund_code = snapshot.get("reference_fund_code")
            reference_fund_name = snapshot.get("reference_fund_name")
            user_universe = snapshot.get("user_universe", [])
            benchmark = snapshot.get("benchmark_index") or {}
            result = self._envelope(
                "data_researcher",
                stage,
                "运行时快照已通过契约校验。" if eligible else "运行时快照不满足研究条件。",
                [snapshot["snapshot_id"]],
            )
            result.update(
                status="ok" if eligible else "blocked",
                data_snapshot_id=snapshot["snapshot_id"],
                disclosure={
                    "holding_count": len(holdings),
                    "report_ids": sorted({item["report_id"] for item in holdings}),
                    "user_universe_count": len(user_universe),
                },
                market_data={
                    "price_bar_count": int(
                        snapshot.get("price_bar_count", len(snapshot["stock_prices"]))
                    ),
                    "fund_nav_count": int(
                        snapshot.get(
                            "fund_nav_count",
                            len(snapshot.get("fund_nav", [])),
                        )
                    ),
                },
                benchmark_index={
                    "code": benchmark.get("code"),
                    "name": benchmark.get("name"),
                    "is_default": benchmark.get("is_default"),
                    "source": benchmark.get("source"),
                    "reason": benchmark.get("reason"),
                    "observation_count": benchmark.get("observation_count", 0),
                },
                fund_profile={
                    "fund_type": snapshot.get("fund_type"),
                    "fund_benchmark": snapshot.get("fund_benchmark"),
                    "investment_strategy": snapshot.get("investment_strategy"),
                    "investment_objective": snapshot.get("investment_objective"),
                },
                holdings_snapshot={
                    "report_id": snapshot.get("complete_report_id")
                    or first_holding.get("report_id"),
                    "report_date": first_holding.get("report_date"),
                    "availability_date": first_holding.get("availability_date"),
                    "complete_report_kind": snapshot.get("complete_report_kind"),
                    "complete_report_id": snapshot.get("complete_report_id"),
                    "holding_count": len(holdings),
                    "known_weight_sum": round(
                        sum(float(item.get("weight", 0.0)) for item in holdings),
                        8,
                    ),
                },
                industry_allocation_summary=snapshot.get("industry_allocation", []),
                bond_holdings_summary={
                    "count": len(snapshot.get("bond_holdings", [])),
                    "weight_sum": round(
                        sum(
                            float(item.get("weight", 0.0))
                            for item in snapshot.get("bond_holdings", [])
                        ),
                        8,
                    ),
                },
                asset_allocation_summary=snapshot.get("asset_allocation", []),
                simulation_rules=[
                    "股票池限定为最近一期完整披露持仓，除非后续角色明确记录扩展理由。",
                    "所有候选收益必须基于 as_of 前最近回看窗口的共同交易日数据计算。",
                    "未披露或非股票部分按现金处理，不把已披露权重归一化到 100%。",
                    "不得把模拟组合描述成基金真实持仓，差异只作为可能的调仓信号。",
                ],
                simulation_constraints={"max_single_stock_weight": 0.2},
                quality_checks=quality["checks"],
                eligible=eligible,
                handoff={
                    "for_research_director": quality["warnings"],
                    "for_portfolio_researchers": ["只能使用快照内的股票和时点数据。"],
                    "for_risk_researcher": quality["blockers"],
                },
                blockers=quality["blockers"],
                limitations=quality["warnings"] or ["快照仅覆盖输入所列披露、行情和净值。"],
            )
            if task_mode == "portfolio_build":
                if reference_fund_code:
                    advice_rules = [
                        "研究员2以参考基金最近一期完整持仓为起点优化相对收益；研究员3优先使用用户股票池，行业目标来自参考基金。",
                        "参考基金仅作为风格/行业/持仓参考；最终推荐组合不是基金真实持仓。",
                        "使用 as_of 前回看窗口的行情；现金收益按0处理，不把缺失资产当作已披露持仓。",
                    ]
                    advice_constraints = {"max_single_stock_weight": 0.2}
                else:
                    advice_rules = [
                        "无参考基金分支由 quant_research_researcher 通过 stock-selection 与因子挖掘构建；研究员1/2/3不参与。",
                        "股票池限定为快照用户股票池或默认研究股票池。",
                        "组合持有数量默认8只（未提供可用资金）；提供可用资金时按资金档位选择；任何情况下不超过30只。",
                        "使用 as_of 前回看窗口的行情；现金收益按0处理，不把缺失资产当作已披露持仓。",
                        "最终推荐组合不是实际交易指令，也不构成投资建议。",
                    ]
                    advice_constraints = {
                        "max_single_stock_weight": 0.2,
                        "default_holding_count": 8,
                        "max_holding_count": 30,
                    }
                result.update(
                    fund_profile=(
                        {
                            "fund_type": snapshot.get("fund_type"),
                            "fund_benchmark": snapshot.get("fund_benchmark"),
                            "investment_strategy": snapshot.get("investment_strategy"),
                            "investment_objective": snapshot.get("investment_objective"),
                            "reference_fund_code": reference_fund_code,
                            "reference_fund_name": reference_fund_name,
                        }
                        if reference_fund_code
                        else {}
                    ),
                    holdings_snapshot=(
                        {
                            "report_id": snapshot.get("complete_report_id")
                            or first_holding.get("report_id"),
                            "report_date": first_holding.get("report_date"),
                            "availability_date": first_holding.get("availability_date"),
                            "complete_report_kind": snapshot.get("complete_report_kind"),
                            "complete_report_id": snapshot.get("complete_report_id"),
                            "holding_count": len(holdings),
                            "known_weight_sum": round(
                                sum(
                                    float(item.get("weight", 0.0))
                                    for item in holdings
                                ),
                                8,
                            ),
                        }
                        if holdings
                        else {
                            "holding_count": 0,
                            "known_weight_sum": 0.0,
                            "note": "本次没有参考基金完整持仓。",
                        }
                    ),
                    simulation_rules=advice_rules,
                    simulation_constraints=advice_constraints,
                    handoff={
                        "for_research_director": quality["warnings"],
                        "for_portfolio_researchers": [
                            "按用户投资意向和请求中的选股范围、资金、波动容忍执行；",
                            "股票池和参考基金数据均来自本快照，不得使用未来数据。",
                        ],
                        "for_quant_research_researcher": [
                            "没有参考基金时仅使用本快照或通过 ask 补充的数据；",
                            "因子挖掘须遵守 PIT、IC 样本限制和因子技能中的防过拟合规范。",
                        ],
                        "for_risk_researcher": quality["blockers"],
                    },
                )
            return result
        if stage == "data_request":
            ask_result = self._section(prompt, "ASK_RESULT")
            snapshot = self._section(prompt, "DATA_SNAPSHOT")
            results = ask_result.get("results", [])
            supported = [
                item for item in results if item.get("supported")
            ]
            result = self._envelope(
                "data_researcher",
                stage,
                f"已处理 {len(results)} 项数据请求，其中 {len(supported)} 项获得数据。",
                [snapshot["snapshot_id"]],
            )
            result.update(
                status="ok",
                data_snapshot_id=snapshot["snapshot_id"],
                data_request_results=results,
                benchmark_index={
                    "code": (snapshot.get("benchmark_index") or {}).get("code"),
                },
                eligible=bool(supported),
                quality_checks=[],
                handoff={
                    "for_quant_research_researcher": [
                        item.get("notes", "") for item in results
                    ],
                    "for_risk_researcher": [
                        item.get("notes", "") for item in results
                    ],
                },
                limitations=[
                    item.get("notes", "")
                    for item in results
                    if not item.get("supported")
                ],
            )
            return result
        if stage == "daily_refresh":
            monitor_input = self._section(prompt, "TOOL_RESULTS")
            quality_ok = bool(monitor_input["prices"] and monitor_input["fund_nav"])
            result = self._envelope(
                "data_researcher",
                stage,
                "日频行情与净值已刷新。" if quality_ok else "日频行情或净值缺失。",
                [monitor_input["version_id"], monitor_input["monitor_date"]],
            )
            result.update(
                status="ok" if quality_ok else "needs_more_data",
                data_snapshot_id=None,
                disclosure={},
                market_data={
                    "price_bar_count": len(monitor_input["prices"]),
                    "fund_nav_count": len(monitor_input["fund_nav"]),
                },
                quality_checks=[],
                eligible=quality_ok,
                handoff={"for_risk_researcher": [] if quality_ok else ["缺少当日行情或净值"]},
                blockers=[] if quality_ok else ["缺少当日行情或净值"],
            )
            return result
        raise ValueError(f"数据研究员阶段无效: {stage}")

    def _portfolio_researcher(self, agent: str, stage: str, prompt: str) -> dict[str, Any]:
        result = self._envelope(agent, stage, f"{agent} 完成 {stage} 阶段。")
        result.update(proposals=[], critiques=[], vote=None, changed_from_previous="")
        if stage == "anchor_check":
            tool = self._section(prompt, "TOOL_RESULTS")
            metrics = tool.get("anchor_metrics") or {}
            thresholds = tool.get("thresholds") or {}
            within = bool(tool.get("within_threshold"))
            result["anchor_assessment"] = {
                "no_major_change": within,
                "daily_mse": metrics.get("daily_mse"),
                "total_return_gap": metrics.get("total_return_gap"),
                "shadow_total_return": metrics.get("shadow_total_return"),
                "fund_total_return": metrics.get("fund_total_return"),
                "lookback_days": metrics.get("lookback_days", 0),
                "threshold_daily_mse": thresholds.get("daily_mse", 0.0),
                "threshold_total_return_gap": thresholds.get(
                    "abs_total_return_gap", 0.0
                ),
                "reasoning": (
                    "最近一期完整披露持仓在回看窗口内的日收益 MSE 和总收益差"
                    + ("均未超过阈值，判断没有重大调仓。" if within else "存在明显差异，需要进一步模拟。")
                ),
            }
            anchor = tool.get("anchor_candidate") or {}
            result["evidence_refs"] = [
                item for item in [anchor.get("candidate_id")] if item
            ]
            return result
        if stage in {"simulation_2", "simulation_3", "strategy_advice"}:
            tool = self._section(prompt, "TOOL_RESULTS")
            pool = tool.get("candidate_pool") or []
            if not pool:
                result.update(
                    status="blocked",
                    summary="候选工具没有返回可用结果。",
                    blockers=["候选池为空"],
                )
                return result
            recommended = tool.get("recommended_candidate_id")
            chosen = next(
                (
                    item
                    for item in pool
                    if item.get("candidate_id") == recommended
                ),
                pool[0],
            )
            result["proposals"] = [chosen]
            result["summary"] = (
                f"{agent} 选择 {chosen.get('candidate_id')} 作为模拟候选。"
            )
            result["evidence_refs"] = [chosen.get("candidate_id")]
            return result
        if stage == "discussion":
            candidates = self._section(prompt, "CANDIDATES")
            if not candidates:
                result.update(
                    status="blocked",
                    summary="没有可供讨论的候选。",
                    blockers=["候选为空"],
                )
                return result

            def sort_key(item: dict[str, Any]) -> tuple[float, float, str]:
                metrics = item.get("metrics") or {}
                daily_mse = metrics.get("daily_mse")
                total_gap = metrics.get("total_return_gap")
                return (
                    float(daily_mse) if daily_mse is not None else float("inf"),
                    abs(float(total_gap)) if total_gap is not None else float("inf"),
                    str(item.get("candidate_id")),
                )

            ranking = [
                item["candidate_id"]
                for item in sorted(candidates, key=sort_key)
            ]
            result["vote"] = {
                "ranking": ranking,
                "preferred": ranking[0],
                "reason": "按回看窗口日收益 MSE、总收益差和风险约束排序。",
            }
            result["critiques"] = [
                {
                    "reviewer": agent,
                    "target_candidate_id": item["candidate_id"],
                    "strength": "该候选的权重与量化指标由运行时沙盒计算。",
                    "risk": "模拟权重偏离披露持仓时可能增加解释偏差。",
                    "challenge": "请结合回看窗口 MSE 与行业配置一致性说明选择依据。",
                    "evidence_refs": [item["candidate_id"]],
                }
                for item in candidates
                if item["candidate_id"] != ranking[0]
            ]
            result["evidence_refs"] = ranking
            return result
        if stage == "independent":
            brief = self._section(prompt, "TASK_BRIEF")
            snapshot = self._section(prompt, "DATA_SNAPSHOT")
            try:
                candidate = self._build_candidate(agent, brief, snapshot)
            except ValueError as exc:
                result.update(status="blocked", summary=str(exc), blockers=[str(exc)])
                return result
            result["proposals"] = [candidate]
            result["evidence_refs"] = [snapshot["snapshot_id"]]
            return result
        if stage == "critique":
            candidates = self._section(prompt, "ANONYMIZED_CANDIDATES")
            result["critiques"] = [
                {
                    "reviewer": agent,
                    "target_candidate_id": item["candidate_id"],
                    "strength": "候选具有可追溯的构造参数和运行时指标。",
                    "risk": "验证段与披露覆盖限制仍可能影响稳健性。",
                    "challenge": "请核对运行时约束检查和验证窗指标是否支持当前结论。",
                    "evidence_refs": item.get("evidence_refs", []),
                }
                for item in candidates
            ]
            return result
        if stage == "revision":
            previous = self._section(prompt, "YOUR_PREVIOUS_PROPOSALS")
            revised = []
            for item in previous:
                item = dict(item)
                item["metrics"] = None
                revised.append(item)
            result["proposals"] = revised
            result["changed_from_previous"] = "保留原候选权重；已审阅质询，无新增证据支持修改。"
            result["evidence_refs"] = sorted(
                {ref for item in revised for ref in item.get("evidence_refs", [])}
            )
            return result
        if stage == "vote":
            candidates = self._section(prompt, "FINAL_CANDIDATES")
            ranking = [item["candidate_id"] for item in sorted(candidates, key=self._candidate_sort_key)]
            if not ranking:
                result.update(status="blocked", blockers=["没有可投票的最终候选"])
                return result
            result["vote"] = {
                "voter": agent,
                "ranking": ranking,
                "preferred": ranking[0],
                "reason": "按固定评分表以及运行时验证、跟踪和回撤指标排序。",
            }
            result["evidence_refs"] = ranking
            return result
        raise ValueError(f"组合研究员阶段无效: {stage}")

    def _build_candidate(
        self,
        agent: str,
        brief: dict[str, Any],
        snapshot: dict[str, Any],
    ) -> dict[str, Any]:
        role_number = agent.rsplit("_", 1)[-1]
        holdings = {item["symbol"]: item for item in snapshot["holdings"]}
        universe = list(dict.fromkeys(brief["universe"] or list(holdings)))
        if not universe:
            raise ValueError("允许股票池为空")
        constraints = brief["constraints"]
        cap = float(constraints["max_stock_weight"])
        cash_low, cash_high = map(float, constraints["cash_range"])
        if brief["task_mode"] == "fund_shadow":
            known_weight = sum(float(holdings[symbol]["weight"]) for symbol in universe if symbol in holdings)
            cash = 1.0 - known_weight
            if cash < cash_low - 1e-9 or cash > cash_high + 1e-9:
                raise ValueError("未披露现金比例不在任务约束范围内")
            stock_total = known_weight
        else:
            cash = (cash_low + cash_high) / 2.0 if role_number == "3" else cash_low
            stock_total = 1.0 - cash
        if stock_total > len(universe) * cap + 1e-9:
            raise ValueError("股票池与单票上限无法容纳目标股票仓位")
        if role_number == "1" and holdings:
            raw = {symbol: float(holdings.get(symbol, {}).get("weight", 0.0)) for symbol in universe}
        elif role_number == "2":
            raw = {symbol: self._price_growth(snapshot["stock_prices"], symbol) for symbol in universe}
        else:
            raw = {symbol: 1.0 for symbol in universe}
        weights = self._capped_weights(raw, stock_total, cap)
        violations = [
            f"{symbol} 超过单票上限"
            for symbol, weight in weights.items()
            if weight > cap + 1e-6
        ]
        report_ids = sorted({item["report_id"] for item in snapshot["holdings"]})
        return PortfolioCandidate(
            candidate_id=f"P{role_number}-A",
            task_mode=brief["task_mode"],
            anchor_report_id=brief.get("anchor_report_id"),
            construction_parameters={"style": agent, "weight_source": "deterministic_fixture_rules"},
            stock_weights=weights,
            proxy_weights={},
            cash_weight=cash,
            constraints_check={"passed": not violations, "violations": violations},
            metrics=None,
            rationale="依据当前角色风格、真实披露或快照行情确定性生成，指标交由运行时计算。",
            assumptions=["仅使用任务简报允许的股票和 as_of 前数据。"],
            key_risks=["披露覆盖、拟合窗口和参数选择可能限制结论。"],
            confidence="medium",
            evidence_refs=[snapshot["snapshot_id"], *report_ids],
        ).model_dump(mode="json")

    @staticmethod
    def _price_growth(prices: list[dict[str, Any]], symbol: str) -> float:
        bars = sorted(
            (item for item in prices if item["symbol"] == symbol),
            key=lambda item: item["trade_date"],
        )
        if not bars:
            return 1.0
        return float(bars[-1]["close"]) / float(bars[0]["close"])

    @staticmethod
    def _capped_weights(raw: dict[str, float], total: float, cap: float) -> dict[str, float]:
        if total <= 0:
            return {symbol: 0.0 for symbol in raw}
        result = {symbol: 0.0 for symbol in raw}
        active = set(raw)
        remaining = total
        while active:
            raw_sum = sum(max(0.0, raw[symbol]) for symbol in active)
            if raw_sum <= 0:
                shares = {symbol: remaining / len(active) for symbol in active}
            else:
                shares = {symbol: remaining * max(0.0, raw[symbol]) / raw_sum for symbol in active}
            over_cap = {symbol for symbol, weight in shares.items() if weight > cap + 1e-12}
            if not over_cap:
                result.update(shares)
                remaining = 0.0
                break
            for symbol in over_cap:
                result[symbol] = cap
                remaining -= cap
            active -= over_cap
        difference = total - sum(result.values())
        if abs(difference) > 1e-12:
            for symbol in sorted(result):
                adjusted = result[symbol] + difference
                if 0 <= adjusted <= cap + 1e-9:
                    result[symbol] = adjusted
                    break
        return {symbol: round(weight, 12) for symbol, weight in result.items()}

    def _risk_researcher(self, stage: str, prompt: str) -> dict[str, Any]:
        result = self._envelope("risk_researcher", stage, f"风控完成 {stage} 审查。")
        result.update(candidate_reviews=[], overall_verdict=None, monitor_assessment=None, conditions=[])
        if stage == "pre_selection":
            candidates = self._section(prompt, "FINAL_CANDIDATES")
            quality = self._section(prompt, "DATA_QUALITY")
            reviews = []
            for candidate in candidates:
                checks = candidate.get("constraints_check") or {}
                passed = bool(checks.get("passed")) and candidate.get("metrics") is not None
                reviews.append(
                    {
                        "candidate_id": candidate["candidate_id"],
                        "verdict": "approve" if passed and quality["eligible"] else "reject",
                        "checks": [
                            {
                                "name": "runtime_constraints_and_metrics",
                                "status": "pass" if passed else "fail",
                                "severity": "high",
                                "detail": "约束与指标均由运行时提供。" if passed else "约束或运行时指标缺失。",
                                "evidence_refs": [candidate["candidate_id"]],
                            }
                        ],
                        "issues": [],
                        "conditions": [],
                    }
                )
            approved = [item for item in reviews if item["verdict"] != "reject"]
            overall = "reject" if not approved else ("approve" if len(approved) == len(reviews) else "approve_with_conditions")
            result.update(
                candidate_reviews=reviews,
                overall_verdict=overall,
                evidence_refs=[item["candidate_id"] for item in candidates],
                limitations=["残差仅表示与冻结影子组合不一致，不是基金调仓证据。"],
            )
            return result
        if stage == "monitor_review":
            monitor = self._section(prompt, "MONITOR_SUMMARY")
            verdict = monitor["alert_level"] if monitor["data_quality_ok"] else "block_alert"
            result.update(
                monitor_assessment={
                    "verdict": verdict,
                    "data_quality_ok": monitor["data_quality_ok"],
                    "reasons": ["预警级别和数据质量来自确定性日频工具。"],
                    "required_follow_up": [] if verdict == "normal" else ["按冻结阈值继续观察或复核。"],
                },
                evidence_refs=[monitor["monitor_id"]],
                limitations=["残差异常不是基金经理已经调仓的证明。"],
            )
            return result
        raise ValueError(f"风控阶段无效: {stage}")

    def _quant_researcher(self, stage: str, prompt: str) -> dict[str, Any]:
        result = self._envelope(
            "quant_research_researcher",
            stage,
            f"量化研究研究员完成 {stage} 阶段。",
        )
        result.update(
            proposals=[],
            ranking=[],
            factor_analysis={},
            selection_plan=None,
            ask=[],
        )
        if stage == "stock_selection":
            baseline = self._section(prompt, "SELECTION_BASELINE")
            result["selection_plan"] = baseline
            result["summary"] = "按 stock-selection 技能将用户意图转为可执行筛选条件。"
            result["evidence_refs"] = [
                self._section(prompt, "DATA_SNAPSHOT")["snapshot_id"]
            ]
            return result
        if stage == "factor_research":
            tool = self._section(prompt, "TOOL_RESULTS")
            pool = tool.get("candidate_pool") or []
            if not pool:
                result.update(
                    status="blocked",
                    summary="因子工具没有返回候选。",
                    blockers=["候选池为空"],
                )
                return result
            recommended = tool.get("recommended_candidate_id")
            ordered = sorted(
                pool,
                key=lambda item: (
                    0 if item.get("candidate_id") == recommended else 1,
                    str(item.get("candidate_id")),
                ),
            )
            chosen = ordered[0]
            result["proposals"] = [chosen]
            result["ranking"] = [item["candidate_id"] for item in ordered]
            result["factor_analysis"] = tool.get("factor_analysis") or {}
            result["selection_plan"] = tool.get("selection_plan")
            result["summary"] = (
                f"选择因子组合候选 {chosen.get('candidate_id')}，"
                "所有指标来自运行时因子挖掘和沙盒评估。"
            )
            result["evidence_refs"] = [
                chosen.get("candidate_id"),
                self._section(prompt, "DATA_SNAPSHOT")["snapshot_id"],
            ]
            result["limitations"] = [
                *((tool.get("factor_analysis") or {}).get("limitations") or []),
                *((tool.get("condition_notes") or [])),
            ]
            return result
        raise ValueError(f"量化研究研究员阶段无效: {stage}")

    def _report_editor(self, stage: str, prompt: str) -> dict[str, Any]:
        result = self._envelope("report_editor", stage, f"生成 {stage}。")
        if stage == "short_report":
            anchor_check = self._section(prompt, "ANCHOR_CHECK")
            version = self._section(prompt, "FROZEN_VERSION")
            thresholds = self._section(prompt, "LOOKBACK_AND_THRESHOLDS")
            tool = anchor_check.get("anchor_tool_result") or {}
            metrics = tool.get("anchor_metrics") or {}
            refs = [
                version.get("version_id"),
                (tool.get("anchor_candidate") or {}).get("candidate_id"),
            ]
            refs = [item for item in refs if item]
            markdown = (
                f"截至 {version.get('as_of')}，最近一期完整披露持仓在最近 "
                f"{metrics.get('lookback_days', 0)} 个交易日内的日收益 MSE 为 "
                f"{metrics.get('daily_mse')}，总收益差为 {metrics.get('total_return_gap')}，"
                f"均未超过阈值（{thresholds.get('daily_mse_threshold')} / "
                f"{thresholds.get('abs_total_return_gap_threshold')}），判断没有重大调仓；"
                f"已采用该完整持仓作为冻结影子组合 `{version.get('version_id')}`。"
            )
            result.update(
                report_type="short_report",
                title=f"基金持仓模拟简报 {version.get('as_of')}",
                executive_summary="完整披露持仓与基金实际收益高度一致，未见重大调仓。",
                markdown=markdown,
                citations=[
                    {
                        "claim": "完整披露持仓与基金实际收益的差异未超过阈值。",
                        "evidence_refs": refs,
                    }
                ],
                missing_information=[],
                evidence_refs=refs,
            )
            return result
        if stage == "advice_report":
            selected = self._section(prompt, "FINAL_SELECTED_CANDIDATE")
            version = self._section(prompt, "FROZEN_VERSION")
            risk = self._section(prompt, "RISK_REVIEW")
            selection = self._section(prompt, "SELECTION")
            intent = self._section(prompt, "INVESTMENT_INTENT")
            params = selected.get("construction_parameters") or {}
            metrics = selected.get("metrics") or {}
            holdings = sorted(
                (selected.get("stock_weights") or {}).items(),
                key=lambda item: (-float(item[1]), item[0]),
            )[:10]
            holding_lines = "\n".join(
                f"- {symbol}: {float(weight):.2%}"
                for symbol, weight in holdings
            ) or "- 无可展示股票权重。"
            refs = [
                item
                for item in [
                    version.get("version_id"),
                    selected.get("candidate_id"),
                    version.get("snapshot_id"),
                ]
                if item
            ]
            visualization = (
                self._section(prompt, "VISUALIZATION")
                if "<VISUALIZATION>" in prompt
                else {}
            )
            benchmark = visualization.get("benchmark_index") or {}
            if visualization.get("series_points") and benchmark.get("available"):
                chart_notes = (
                    f"窗口内最终组合累计收益率为 "
                    f"{visualization.get('portfolio_total_return')}，基准 "
                    f"{benchmark.get('name') or benchmark.get('code')} 累计收益率为 "
                    f"{benchmark.get('total_return')}；基准为默认中证500。"
                    if benchmark.get("is_default")
                    else f"窗口内最终组合累计收益率为 "
                    f"{visualization.get('portfolio_total_return')}，"
                    f"基准累计收益率为 {benchmark.get('total_return')}。"
                )
            elif visualization.get("series_points"):
                chart_notes = (
                    f"窗口内最终组合累计收益率为 "
                    f"{visualization.get('portfolio_total_return')}；"
                    "基准指数数据未取得，未展示基准比较。"
                )
            else:
                chart_notes = "本次未能生成可视化图表，详见报告限制说明。"
            if "<REFERENCE_FUND>" in prompt:
                reference = self._section(prompt, "REFERENCE_FUND")
                changes = self._section(prompt, "WEIGHT_CHANGE_ANALYSIS")
                discussion = self._section(prompt, "DISCUSSION_SUMMARY")
                top_changes = changes.get("changes", [])[:8]
                change_lines = "\n".join(
                    f"- {item['symbol']}: {item['anchor_weight']} → "
                    f"{item['selected_weight']}（{item['delta']:+.6f}）"
                    for item in top_changes
                ) or "- 相对参考基金完整持仓未发生显著变化。"
                markdown = (
                    f"# 自主策略参考基金组合建议报告\n\n"
                    f"用户希望参考「{reference.get('reference_fund_name')}」"
                    f"（{reference.get('reference_fund_code')}）的风格和持仓。"
                    f"本报告根据用户投资意向（资金：{intent.get('available_capital')}，"
                    f"波动容忍：{intent.get('volatility_tolerance')}，选股方式："
                    f"{intent.get('selection_method')}）给出模拟推荐。\n\n"
                    f"## 最终推荐组合\n\n"
                    f"最终选择 `{selected.get('candidate_id')}`，冻结版本 "
                    f"`{version.get('version_id')}`，风控结论为 {risk.get('overall_verdict')}。\n\n"
                    f"```json\n{json.dumps(metrics, ensure_ascii=False)}\n```\n\n"
                    f"主要权重：\n\n{holding_lines}\n\n"
                    f"## 相对参考基金完整持仓的变化\n\n{change_lines}\n\n"
                    f"讨论排序为 {selection.get('ranking')}；讨论记录 {len(discussion)} 条。"
                    f"90交易日窗口内，最终组合与参考基金的偏离以及跟踪指数/默认中证500"
                    f"基准见运行时图表。"
                    "以上是研究性模拟推荐，不是基金真实持仓，不构成投资建议。"
                )
                result.update(
                    report_type="advice_report",
                    title=f"自主策略参考基金组合建议报告 {version.get('as_of')}",
                    executive_summary=(
                        f"参考 {reference.get('reference_fund_name')}，"
                        f"推荐候选 {selected.get('candidate_id')}。"
                    ),
                    markdown=markdown,
                    citations=[
                        {
                            "claim": "组合推荐和参考基金偏离来自运行时记录。",
                            "evidence_refs": refs,
                        }
                    ],
                    chart_notes=chart_notes,
                    missing_information=[],
                    evidence_refs=refs,
                )
            else:
                policy = self._section(prompt, "HOLDING_COUNT_POLICY")
                pool = self._section(prompt, "CANDIDATE_POOL")
                factor = (
                    self._section(prompt, "FACTOR_RESEARCH")
                    if "<FACTOR_RESEARCH>" in prompt
                    else {}
                )
                selection_plan = (
                    self._section(prompt, "SELECTION_PLAN")
                    if "<SELECTION_PLAN>" in prompt
                    else {}
                )
                factor_names = [
                    item.get("name")
                    for item in (factor.get("factor_analysis") or {}).get(
                        "factors", []
                    )
                    if item.get("ic_mean") is not None
                ]
                limitations = list(
                    (factor.get("factor_analysis") or {}).get("limitations") or []
                )
                markdown = (
                    f"# 自主策略投资组合建议报告\n\n"
                    f"## 用户投资意向\n\n"
                    f"- 选股范围：{intent.get('investment_scope') or '—'}\n"
                    f"- 选股方式：{intent.get('selection_method') or '—'}\n"
                    f"- 可用资金：{intent.get('available_capital') if intent.get('available_capital') is not None else '未提供'}\n"
                    f"- 可接受波动：{intent.get('volatility_tolerance') or '—'}\n"
                    f"- 其他要求：{intent.get('investment_notes') or '—'}\n\n"
                    f"## 持有数量与候选\n\n"
                    f"规则：{policy.get('rule')}\n\n"
                    f"选股条件：{selection_plan.get('conditions', [])}\n\n"
                    f"因子检验：主要可用因子 {factor_names[:8]}；"
                    f"共检查 {len((factor.get('factor_analysis') or {}).get('factors', []))} 个因子，"
                    f"短窗口 IC 只作描述性依据。\n\n"
                    f"候选池共 {len(pool)} 个；量化研究研究员最终选择 "
                    f"`{selected.get('candidate_id')}`（{params.get('label')}，"
                    f"持有数量 {params.get('holding_count')} 只）。\n\n"
                    f"## 最终推荐组合\n\n"
                    f"冻结版本 `{version.get('version_id')}`，风控结论为 "
                    f"{risk.get('overall_verdict')}。\n\n"
                    f"```json\n{json.dumps(metrics, ensure_ascii=False)}\n```\n\n"
                    f"主要权重：\n\n{holding_lines}\n\n"
                    "因子数据限制了价值/质量/流动性等维度；无参考基金时"
                    "直接由量化研究研究员构建，研究员1/2/3未参与。\n\n"
                    "以上是研究性模拟推荐，不是实际交易指令，不构成投资建议。"
                )
                result.update(
                    report_type="advice_report",
                    title=f"自主策略投资组合建议报告 {version.get('as_of')}",
                    executive_summary=(
                        f"根据用户投资意向推荐候选 {selected.get('candidate_id')}，"
                        f"持有 {params.get('holding_count')} 只股票。"
                    ),
                    markdown=markdown,
                    citations=[
                        {
                            "claim": "推荐组合、持有数量和风险结论来自运行时记录。",
                            "evidence_refs": refs,
                        }
                    ],
                    chart_notes=chart_notes,
                    missing_information=limitations,
                    evidence_refs=refs,
                )
            return result
        if stage == "full_report" and "<FINAL_SELECTED_CANDIDATE>" in prompt:
            anchor_check = self._section(prompt, "ANCHOR_CHECK")
            selected = self._section(prompt, "FINAL_SELECTED_CANDIDATE")
            changes = self._section(prompt, "WEIGHT_CHANGE_ANALYSIS")
            version = self._section(prompt, "FROZEN_VERSION")
            risk = self._section(prompt, "RISK_REVIEW")
            selection = self._section(prompt, "SELECTION")
            tool = anchor_check.get("anchor_tool_result") or {}
            metrics = tool.get("anchor_metrics") or {}
            selected_metrics = selected.get("metrics") or {}
            top_changes = changes.get("changes", [])[:8]
            change_lines = "\n".join(
                f"- {item['symbol']}{(' ' + item['name']) if item.get('name') else ''}: "
                f"{item['anchor_weight']} → {item['selected_weight']}"
                f"（{item['delta']:+.6f}）"
                for item in top_changes
            ) or "- 权重未发生显著变化。"
            refs = [
                item
                for item in [
                    version.get("version_id"),
                    selected.get("candidate_id"),
                    version.get("snapshot_id"),
                ]
                if item
            ]
            markdown = (
                f"# 基金持仓模拟研究报告\n\n"
                f"锚定完整持仓在回看窗口内的日收益 MSE 为 {metrics.get('daily_mse')}，"
                f"总收益差为 {metrics.get('total_return_gap')}，超过预设阈值，需要进一步模拟。\n\n"
                f"## 最终模拟组合\n\n"
                f"最终选择 `{selected.get('candidate_id')}`，冻结版本 `{version.get('version_id')}`，"
                f"风控整体结论为 {risk.get('overall_verdict')}。\n\n"
                f"```json\n{json.dumps(selected_metrics, ensure_ascii=False)}\n```\n\n"
                f"## 可能的持仓变动\n\n{change_lines}\n\n"
                f"讨论排序为 {selection.get('ranking')}。以上变化属于模拟推断，"
                "不是基金真实持仓或调仓证据；本报告仅用于教学研究。"
            )
            result.update(
                report_type="full_report",
                title=f"基金持仓模拟研究报告 {version.get('as_of')}",
                executive_summary=(
                    f"完整披露持仓存在差异，最终采用 {selected.get('candidate_id')} 作为模拟组合。"
                ),
                markdown=markdown,
                citations=[
                    {
                        "claim": "最终模拟组合和权重变化来自运行时记录。",
                        "evidence_refs": refs,
                    }
                ],
                missing_information=[],
                evidence_refs=refs,
            )
            return result
        if stage == "full_report":
            version = self._section(prompt, "PAPER_AND_MONITORING")["version"]
            decision = self._section(prompt, "FINAL_DECISION")
            candidates = self._section(prompt, "CANDIDATES_AND_SCORES")
            selected = next(
                item for item in candidates if item["candidate_id"] == decision["selected_candidate_id"]
            )
            refs = [version["version_id"], selected["candidate_id"], version["snapshot_id"]]
            markdown = (
                f"# 基金影子组合研究报告\n\n"
                f"冻结版本 `{version['version_id']}`，数据快照 `{version['snapshot_id']}`。"
                f"研究总监选择 `{selected['candidate_id']}`，组合权重与指标均由运行时确定性工具保存。\n\n"
                f"## 工具计算指标\n\n```json\n{json.dumps(selected['metrics'], ensure_ascii=False)}\n```\n\n"
                "## 边界\n\n影子组合是模型估计而非真实持仓；尚未开始的监测不作推测。"
                "本报告仅用于教学研究，不构成投资建议。"
            )
            result.update(
                report_type="full_report",
                title=f"影子组合研究报告 {version['as_of']}",
                executive_summary=f"已冻结版本 {version['version_id']}。",
                markdown=markdown,
                citations=[{"claim": "冻结版本与选中候选来自运行时记录。", "evidence_refs": refs}],
                missing_information=["尚无日频监测数据。"],
                evidence_refs=refs,
            )
            return result
        if stage == "daily_brief":
            monitor = self._section(prompt, "MONITOR_SUMMARY")
            risk = self._section(prompt, "RISK_MONITOR_REVIEW")
            director = self._section(prompt, "DIRECTOR_MONITOR_REVIEW")
            refs = [monitor["monitor_id"], monitor["version_id"]]
            markdown = (
                f"# 日频监测简报 {monitor['monitor_date']}\n\n"
                f"- 目标基金收益：{monitor['fund_return']}\n"
                f"- 影子组合收益：{monitor['shadow_return']}\n"
                f"- 当日残差：{monitor['residual']}\n"
                f"- 累计残差：{monitor['cumulative_residual']}\n"
                f"- 预警级别：{monitor['alert_level']}\n\n"
                f"风控结论为 {risk['monitor_assessment']['verdict']}，研究总监动作是 "
                f"{director['monitor_review']['action']}。残差不是调仓证据，不构成投资建议。"
            )
            result.update(
                report_type="daily_brief",
                title=f"日频监测简报 {monitor['monitor_date']}",
                executive_summary=f"{monitor['monitor_date']} 预警级别为 {monitor['alert_level']}。",
                markdown=markdown,
                citations=[{"claim": "监测数值来自确定性工具。", "evidence_refs": refs}],
                missing_information=[],
                evidence_refs=refs,
            )
            return result
        raise ValueError(f"报告阶段无效: {stage}")
