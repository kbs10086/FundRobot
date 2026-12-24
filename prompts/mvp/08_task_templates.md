# 任务模板

> 说明：基金模拟主流程已由运行时编排为 `intake → data_researcher/snapshot → portfolio_researcher_1/anchor_check → 视情况 simulation_2/simulation_3 → discussion → risk_researcher/pre_selection → report_editor`；自主策略研究主流程由运行时编排为 `intake → data_researcher/snapshot → quant_research_researcher/stock_selection → quant_research_researcher/factor_research 或 portfolio_researcher_2/3`；无参考基金时量化研究研究员经风控和报告生成，参考基金模式保留 discussion → risk_researcher/pre_selection → advice_report。本文件保留历史模板和角色字段约定，旧的 brief/committee/independent/revision 等阶段不再由当前主流程使用。

以下模板由运行时填充后作为 **user message**，对应角色的 `system prompt` 由 `00_shared_contract.md` 和该角色文件拼接。

约定：

- `{{...}}` 是运行时占位符，填入真实内容；JSON 直接内联，不要只给本地文件路径；
- 所有模板必须带上 `<RUN_CONTEXT>`，并确保所有 Agent 使用同一个 `run_id`、`as_of`、`task_mode` 和 `data_snapshot_id`；
- 不要在任务模板中写入 API Key、密钥或与其他任务无关的用户隐私；
- 如果运行环境提供原生工具调用，则可在保留这些模板的同时暴露工具；如果端点不支持工具，由运行时预先执行工具并把结果填入工具结果占位符；
- 模板只提供任务和材料；不要改变共享规则或让 Agent 跳过流程。

## 0. 通用运行上下文

```text
<RUN_CONTEXT>
run_id: {{run_id}}
as_of: {{as_of}}
task_mode: {{task_mode}}
data_snapshot_id: {{data_snapshot_id}}
locale: zh-CN
prompt_version: mvp-0.1
</RUN_CONTEXT>
```

## 1. 研究总监：intake

```text
<RUN_CONTEXT>
...
</RUN_CONTEXT>

<USER_REQUEST>
{{user_request}}
</USER_REQUEST>

<KNOWN_STATE>
{{known_state_json}}
</KNOWN_STATE>

请执行 research_director 的 intake 阶段。

要求：
1. 判断 task_mode，整理目标基金代码、窗口、约束和交付物；fund_shadow 提供非空基金代码即满足本阶段基金标识要求；
2. 只标出影响 intake 本身的缺失或冲突，不要求提前确认基金名称、份额类别、股票池、锚定报告、代理规则或数据快照；
3. data_snapshot_id 为空、snapshot_available=false 是正常初始状态；后续由 data_researcher 获取名称、持仓和快照，再由 brief 确定股票池与代理规则；
4. 不要在数据快照尚未可用时生成候选，也不要自行选择用户未提供的目标代码；结构化请求有效时必须 status=ok；
5. 按 research_director 的输出 JSON 格式返回结果，task_brief=null、scorecard=null，next_actions 指向 snapshot。
```

## 2. 数据研究员：snapshot

```text
<RUN_CONTEXT>
...
</RUN_CONTEXT>

<USER_REQUEST_OR_TASK_BRIEF>
{{user_request_or_preliminary_brief_json}}
</USER_REQUEST_OR_TASK_BRIEF>

<TOOL_RESULTS>
{{tool_results_json}}
</TOOL_RESULTS>

请执行 data_researcher 的 snapshot 阶段：
1. 构建或校验统一数据快照；
2. 检查基金/股票池、持仓、净值、行情、基准、日期对齐、单位和数据质量；
3. 给出 eligible、警告、阻断项和给其他角色的 handoff；
4. 不要生成候选、投资结论或最终报告。
```

## 3. 研究总监：brief

```text
<RUN_CONTEXT>
...
</RUN_CONTEXT>

<DATA_RESEARCHER_OUTPUT>
{{data_researcher_output_json}}
</DATA_RESEARCHER_OUTPUT>

请执行 research_director 的 brief 阶段：
1. 基于可用数据快照，确定最终 task_brief；
2. 固定评分表、tie-break、候选数量和每个组合研究员的任务边界；
3. 明确允许的股票范围、代理/现金规则、拟合窗、验证窗、监测起始日和任何数据警告；
4. 如果快照 blocked/不够用，输出 needs_more_data 或 blocked，不要继续；
5. 按 research_director 的输出 JSON 格式返回结果。
```

## 4. 组合研究员 1/2/3：independent

分别对 `portfolio_researcher_1`、`portfolio_researcher_2`、`portfolio_researcher_3` 使用对应 system prompt，并行发送；三者互不可见。

```text
<RUN_CONTEXT>
...
</RUN_CONTEXT>

<TASK_BRIEF>
{{task_brief_json}}
</TASK_BRIEF>

<DATA_SNAPSHOT_SUMMARY>
{{data_snapshot_summary_json}}
</DATA_SNAPSHOT_SUMMARY>

<SCORECARD>
{{scorecard_json}}
</SCORECARD>

<TOOL_RESULTS>
{{tool_results_json}}
</TOOL_RESULTS>

请执行你的 independent 阶段：
1. 优先使用 `<TOOL_RESULTS>` 中运行时工具已构建并评估的候选池，按你的角色任务和约束选择 1–2 个候选组合；如提出调整，说明依据，指标与约束检查以运行时重算为准；
2. 不使用监测窗或未来数据；
3. 不查看或推测其他组合研究员的方案；
4. 每个候选给出构造参数、权重、约束检查、完整指标、理由、风险、证据和不确定性；
5. 按你的输出 JSON 格式返回结果。
```

## 5. 组合研究员 1/2/3：critique

将其他候选以匿名方式提供，不要在输入中暴露作者身份。候选 ID 和评分表必须保留。

```text
<RUN_CONTEXT>
...
</RUN_CONTEXT>

<TASK_BRIEF>
{{task_brief_json}}
</TASK_BRIEF>

<SCORECARD>
{{scorecard_json}}
</SCORECARD>

<YOUR_PREVIOUS_PROPOSALS>
{{your_previous_proposals_json}}
</YOUR_PREVIOUS_PROPOSALS>

<ANONYMIZED_CANDIDATES>
{{anonymized_candidates_json}}
</ANONYMIZED_CANDIDATES>

请执行你的 critique 阶段：
1. 对每个匿名候选给出一个优点、一个风险和至少一项可验证的质疑；
2. 引用具体指标或证据，不评价作者身份；
3. proposals 为空，vote 为 null；
4. 不修改自己的候选（修订留到 revision 阶段）；
5. 按你的输出 JSON 格式返回结果。
```

## 6. 组合研究员 1/2/3：revision

```text
<RUN_CONTEXT>
...
</RUN_CONTEXT>

<TASK_BRIEF>
{{task_brief_json}}
</TASK_BRIEF>

<SCORECARD>
{{scorecard_json}}
</SCORECARD>

<YOUR_PREVIOUS_PROPOSALS>
{{your_previous_proposals_json}}
</YOUR_PREVIOUS_PROPOSALS>

<CRITIQUES>
{{critiques_json}}
</CRITIQUES>

<TOOL_RESULTS>
{{tool_results_json}}
</TOOL_RESULTS>

请执行你的 revision 阶段：
1. 逐条回应针对你方案的批评，说明采纳与否及原因；
2. 若需修改候选，可从 `<TOOL_RESULTS>` 的候选池中选择，或在职责内提出有依据的调整，由运行时校验；
3. 输出修订后的候选；
4. 不使用监测窗或未来数据；
5. 按你的输出 JSON 格式返回结果。
```

## 7. 组合研究员 1/2/3：vote

```text
<RUN_CONTEXT>
...
</RUN_CONTEXT>

<TASK_BRIEF>
{{task_brief_json}}
</TASK_BRIEF>

<SCORECARD>
{{scorecard_json}}
</SCORECARD>

<FINAL_CANDIDATES>
{{final_candidates_json}}
</FINAL_CANDIDATES>

<VOTING_RULES>
按固定评分表排序；不因作者身份加分；不使用监测窗数据。
</VOTING_RULES>

请执行你的 vote 阶段：
1. 给出完整排序、首选和依据；
2. proposals 为空，critiques 可为空；
3. 不修改候选；
4. 按你的输出 JSON 格式返回结果。
```

## 8. 研究总监：committee 检查

```text
<RUN_CONTEXT>
...
</RUN_CONTEXT>

<TASK_BRIEF>
{{task_brief_json}}
</TASK_BRIEF>

<SCORECARD>
{{scorecard_json}}
</SCORECARD>

<PROPOSALS>
{{proposals_json}}
</PROPOSALS>

<DATA_QUALITY>
{{data_quality_json}}
</DATA_QUALITY>

请执行 research_director 的 committee 阶段：
1. 检查三名组合研究员是否各有有效、可追溯的候选；
2. 检查候选是否满足约束、是否明显同质化、是否使用了范围外数据；
3. 列出需要质询的问题；
4. 若有问题，指出具体组合研究员和需要修改的内容，并返回 needs_revision；
5. 不在此阶段做最终选择。
```

## 9. 风控研究员：pre_selection

```text
<RUN_CONTEXT>
...
</RUN_CONTEXT>

<TASK_BRIEF>
{{task_brief_json}}
</TASK_BRIEF>

<DATA_QUALITY>
{{data_quality_json}}
</DATA_QUALITY>

<FINAL_CANDIDATES>
{{final_candidates_json}}
</FINAL_CANDIDATES>

<DISCUSSION_SUMMARY>
{{discussion_summary_json}}
</DISCUSSION_SUMMARY>

<RISK_SCOPE>pre_selection</RISK_SCOPE>

请执行 risk_researcher 的 pre_selection 阶段：
1. 逐候选检查数据时点、约束、拟合/验证、稳健性和监测可解释性；
2. 给出每个候选的 verdict，以及整体结论；
3. 引用工具证据；本运行环境由运行时预先执行工具，无法额外独立复核的事项写入 limitations；
4. 不要改权重、不要选择最终组合、不要提出交易指令。
```

## 10. 研究总监：decision

```text
<RUN_CONTEXT>
...
</RUN_CONTEXT>

<TASK_BRIEF>
{{task_brief_json}}
</TASK_BRIEF>

<SCORECARD>
{{scorecard_json}}
</SCORECARD>

<FINAL_CANDIDATES>
{{final_candidates_json}}
</FINAL_CANDIDATES>

<DISCUSSION_AND_VOTES>
{{discussion_and_votes_json}}
</DISCUSSION_AND_VOTES>

<RISK_REVIEW>
{{risk_review_json}}
</RISK_REVIEW>

请执行 research_director 的 decision 阶段：
1. 核验风控结论和固定评分表；
2. 选出最终候选，或说明为什么不能选；
3. 记录投票、不同意见、风控条件和冻结决定；
4. 不修改权重，不绕过风控；
5. 按 research_director 输出 JSON 格式返回结果。
```

## 11. 报告编辑员：full_report

```text
<RUN_CONTEXT>
...
</RUN_CONTEXT>

<FINAL_DECISION>
{{final_decision_json}}
</FINAL_DECISION>

<CANDIDATES_AND_SCORES>
{{candidates_and_scores_json}}
</CANDIDATES_AND_SCORES>

<DISCUSSION_SUMMARY>
{{discussion_summary_json}}
</DISCUSSION_SUMMARY>

<RISK_REVIEW>
{{risk_review_json}}
</RISK_REVIEW>

<PAPER_AND_MONITORING>
{{paper_and_monitoring_json}}
</PAPER_AND_MONITORING>

<DATA_QUALITY>
{{data_quality_json}}
</DATA_QUALITY>

请执行 report_editor 的 full_report 阶段：
1. 按报告结构整理已完成的流程、候选、讨论、风控和监测状态；
2. 只复述/引用输入中的事实和数字，不新增计算或新结论；
3. 明确区分披露事实、工具计算、模型估计和研究推断；
4. 若没有模拟盘/监测数据，明确写“尚未开始”；
5. 按 report_editor 输出 JSON 格式返回结果。
```

## 12. 数据研究员：daily_refresh

```text
<RUN_CONTEXT>
...
</RUN_CONTEXT>

<FROZEN_VERSION>
{{frozen_portfolio_version_json}}
</FROZEN_VERSION>

<MONITORING_REQUIREMENTS>
{{monitoring_requirements_json}}
</MONITORING_REQUIREMENTS>

<TOOL_RESULTS>
{{tool_results_json}}
</TOOL_RESULTS>

请执行 data_researcher 的 daily_refresh 阶段：
1. 刷新指定交易日所需的行情、目标基金净值和基准数据；
2. 检查净值是否更新、行情日期、停牌、缺失和口径；
3. 若净值未更新，返回 needs_more_data，不要用前一日净值代替；
4. 输出新的数据快照和给监测/风控的 handoff；
5. 不生成预警之外的交易建议。
```

## 13. 确定性日频监测（非 LLM）

以下步骤由沙盒中的监测服务执行，不交给 LLM 计算：

```text
输入：frozen_portfolio_version、当日行情、目标基金净值、上一交易日估值
1. 对齐交易日，校验数据快照；
2. 更新虚拟账本中持仓/现金的当日估值（买入持有规则，不做日频调仓）；
3. 计算影子组合收益、目标基金收益、日残差和累计残差；
4. 计算持仓贡献和未解释部分；
5. 按冻结的校准阈值生成 alert_level 和证据；
6. 保存 portfolio_nav_daily、monitor_run 和 snapshot_id；
7. 将 monitor_summary 交给风控和研究总监。
```

## 14. 风控研究员：monitor_review

```text
<RUN_CONTEXT>
...
</RUN_CONTEXT>

<MONITOR_SUMMARY>
{{monitor_summary_json}}
</MONITOR_SUMMARY>

<CALIBRATION_AND_THRESHOLDS>
{{calibration_and_thresholds_json}}
</CALIBRATION_AND_THRESHOLDS>

<RISK_SCOPE>monitor_review</RISK_SCOPE>

请执行 risk_researcher 的 monitor_review 阶段：
1. 检查数据新鲜度、净值日期、残差计算和阈值是否遵守冻结规则；
2. 判断是否需要 normal / watch / escalate / block_alert；
3. 不把残差解释为已证实的调仓，不提出交易指令；
4. 按风控输出 JSON 格式返回结果。
```

## 15. 研究总监：monitor_review

```text
<RUN_CONTEXT>
...
</RUN_CONTEXT>

<MONITOR_SUMMARY>
{{monitor_summary_json}}
</MONITOR_SUMMARY>

<RISK_MONITOR_REVIEW>
{{risk_monitor_review_json}}
</RISK_MONITOR_REVIEW>

请执行 research_director 的 monitor_review 阶段：
1. 根据监测摘要和风控意见选择 observe / watch / convene_committee / recalibrate / block_alert；
2. 不使用监测期之后的数据，不在无新持仓报告时擅自重新拟合；
3. 说明是否触发复核、需要谁参与、需要哪些数据；
4. 按 research_director 输出 JSON 格式返回结果。
```

## 16. 报告编辑员：daily_brief

```text
<RUN_CONTEXT>
...
</RUN_CONTEXT>

<MONITOR_SUMMARY>
{{monitor_summary_json}}
</MONITOR_SUMMARY>

<RISK_MONITOR_REVIEW>
{{risk_monitor_review_json}}
</RISK_MONITOR_REVIEW>

<DIRECTOR_MONITOR_REVIEW>
{{director_monitor_review_json}}
</DIRECTOR_MONITOR_REVIEW>

请执行 report_editor 的 daily_brief 阶段：
1. 写清日期、数据状态、目标基金和影子组合的当日收益；
2. 给出残差、贡献、风险意见和下一步观察点；
3. 数据缺失时写无法比较，不补数；
4. 不新增计算、不改变结论、不提供交易建议；
5. 按 report_editor 输出 JSON 格式返回结果。
```
