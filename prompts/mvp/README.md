# 基金影子组合与自主策略多智能体系统：MVP Prompt 包

版本：`2.0.0`  
用途：课程 / 研究型 Agent 作业。系统既可以用公开披露持仓模拟基金，也可以根据用户投资意向做自主策略组合建议；支持可选参考公募基金的风格模仿。风控审查后由运行时冻结，交给统一沙盒中的虚拟账本做日频监测。本文件描述 2.0 主流程；`08_task_templates.md` 保留历史阶段模板，旧 `brief`/`independent`/`committee`/`critique`/`revision`/`vote`/`decision` 阶段已不再由主流程调用。

## 1. 角色

当前按 **8 个角色**编写（2.0 新增量化研究研究员）：

| 文件 | Agent ID | 角色 | 核心职责 |
|---|---|---|---|
| `01_research_director.system.md` | `research_director` | 研究总监（主持人） | 在 `intake` 解析用户请求与自然语言投资需求（`parsed_intent`），参与日频监测复核；主流程不使用其旧版 `brief`/`committee`/`decision` 选优阶段 |
| `02_data_researcher.system.md` | `data_researcher` | 数据研究员 | 构建/审查统一快照：完整持仓、参考基金画像、行业配置、债券/资产配置、用户/默认股票池、基金跟踪指数或默认中证500基准、模拟硬规则；在 `data_request` 阶段审查并汇总 `ask` 补充数据 |
| `03_portfolio_researcher_1.system.md` | `portfolio_researcher_1` | 组合模拟研究员 1（完整持仓锚定型） | 用最近一期完整披露持仓做锚定检查，比较回看窗口 `daily_mse`/`total_return_gap` 判断是否重大调仓；在详细模拟路径参与讨论投票；不参与自主策略 |
| `04_portfolio_researcher_2.system.md` | `portfolio_researcher_2` | 组合模拟研究员 2（权重优化型） | 基金模拟和参考基金自主策略中，在候选池内选择相对基金日收益 MSE 更低的权重优化组合；不参与无参考基金分支 |
| `05_portfolio_researcher_3.system.md` | `portfolio_researcher_3` | 组合模拟研究员 3（行业策略型） | 基金模拟和参考基金自主策略中做行业贴合候选；无参考基金分支由量化研究研究员负责，不启动本角色 |
| `06_risk_researcher.system.md` | `risk_researcher` | 风控研究员 | 选优前审查（接收 `risk.analyze`，可按需 `ask` 补充数据）与日频监测审查；独立给出通过/有条件通过/拒绝 |
| `07_report_editor.system.md` | `report_editor` | 报告编辑员 | 生成基金简报/详细模拟报告、自主策略建议报告和日频简报；在 `full_report`/`advice_report` 中解读 `VISUALIZATION` 并填写 `chart_notes`，图表由运行时插入 |
| `09_quant_research_researcher.system.md` | `quant_research_researcher` | 量化研究研究员 | 无参考基金时，先输出 `stock_selection` 筛选条件，再在 `factor.mining` 候选池中选择组合并说明因子 IC/ICIR、风险与数据限制；可按需 `ask` |

当前实现只使用一个 `risk_researcher` 角色，按 `stage=pre_selection` 与 `stage=monitor_review` 区分审查范围。如果确实需要两名风控，可复用 `06`，在运行上下文分别设置 `risk_scope=pre_selection` 和 `risk_scope=monitor_review`，让两人只做自己阶段的审查，不要同时用同一份检查范围。

## 2. 组装方式

实际运行时由 `src/fund_shadow/prompting.py` 组装消息：

```text
system_prompt = 00_shared_contract.md + "\n\n" + 该角色 .system.md
                + [仅 quant_research_researcher] 自动加载的技能全文
user_prompt   = <RUN_CONTEXT> + 各阶段输入段（如 TOOL_RESULTS、DATA_SNAPSHOT、
                PARSED_INTENT、REQUEST、CANDIDATES、ASK_RESULTS 等）+ 本阶段 instruction
```

`08_task_templates.md` 保留历史阶段模板与字段约定，供对照和兼容参考，不是当前主流程的运行时输入；实际各阶段输入段和指令由 `orchestrator.py` 按阶段组装。

注意：`00_shared_contract.md` 中关于旧版 `brief`/`discussion`/`decision` 的讨论纪律，以及 `08_task_templates.md` 的旧阶段模板，只作为兼容参考保留；2.0 主流程以本 README、各角色 system prompt 和运行时编排为准。

技能加载仅对 `quant_research_researcher` 生效：`skills/stock-selection/SKILL.md` 与 `skills/factor/` 下的全部 `.md` 会自动加载（当前共 5 个文件）：

- `skills/stock-selection/SKILL.md`：把自然语言意图转成可执行筛选条件，处理行业/主题歧义和数据限制；
- `skills/factor/factor_design_and_catalog.md`：因子经济学逻辑与 A 股因子库；
- `skills/factor/factor_statistical_testing.md`：Rank IC、ICIR 等统计检验规范；
- `skills/factor/factor_stock_selection_execution.md`：因子策略实际选股、配权与执行规范；
- `skills/factor/factor_crowding_attribution_lifecycle.md`：多因子组合、归因与拥挤度风控规范。

要求：

- 每次运行使用同一个 `run_id`、`as_of`、`task_mode`、`data_snapshot_id`；
- 每个角色独立调用，不要把 8 个角色塞进一次模型调用；
- 基金模拟中研究员 1 先单独做锚定检查；研究员 2/3 的 `simulation_2`/`simulation_3` 由运行时分别注入各自的确定性候选工具结果，互不读取对方输出；进入 `discussion` 后，参与的研究员并行给出排序与投票；
- 自主策略参考基金分支由研究员 2/3 分别提交候选后进入 `discussion`；无参考基金分支只调用 `quant_research_researcher`、`risk_researcher`、`report_editor` 等角色，不启动研究员 1/2/3；
- 输入中涉及的大 JSON 直接内联，不要只给一个模型无法访问的文件路径；
- 不要将 API Key 写进任何 prompt、任务模板或日志。

## 3. 主流程

### 3.1 基金持仓模拟（`fund_shadow`）

```text
研究总监 intake
  → 数据研究员 snapshot（完整持仓/基准/策略/行业/债券/资产配置、跟踪指数或默认中证500）
  → 组合模拟研究员 1 anchor_check（完整披露持仓 + 最近回看窗口 90 个交易日 MSE/总收益差）
     ├─ 两项均在阈值内：判断没有重大调仓，跳过研究员 2/3 和风控
     │  → 运行时冻结锚定组合并登记虚拟账本
     │  → 报告编辑员 short_report
     └─ 存在明显差异：
        → 组合模拟研究员 2 simulation_2（以完整持仓为起点优化权重）
        → 组合模拟研究员 3 simulation_3（以行业配置和投资策略为主构造候选）
        → 研究员 1/2/3 discussion（并行排序、投票；不得改候选）
        → 风控研究员 pre_selection（注入 risk.analyze；必要时 ask → 数据研究员 data_request）
        → 运行时选择风控通过且排序最高的候选并冻结
        → 报告编辑员 full_report（含 SVG/CSV 可视化附件）
  → 每个交易日：数据刷新 → 确定性 monitor 工具 → 风控 monitor_review
    → 研究总监 monitor_review → 报告编辑员 daily_brief
```

只有以下情况才开启新一轮研究并产生新版本：

- 新一期基金持仓报告在 `as_of` 前已经可得；
- 日频残差触发复评，并且数据质量检查通过；
- 研究总监批准复核。

不能每天重新拟合权重，否则残差就不再表示“与冻结影子组合的偏离”。基金模拟主线不再使用旧版 `brief → independent → committee → critique → revision → vote → decision` 流程；旧阶段模板保留作兼容参考。

### 3.2 自主策略研究（`portfolio_build`）

```text
用户一次性输入自然语言需求（研究总监 intake 解析为 parsed_intent）
→ 数据研究员 snapshot（用户股票池或默认沪深300股票池；参考基金跟踪指数或默认中证500）
   ├─ 没有参考基金：
   │    → 量化研究研究员 stock_selection（stock-selection 技能产出可执行条件）
   │    │     ↺ 必要时 ask → 数据研究员 data_request
   │    → 量化研究研究员 factor_research（factor.mining 候选；必要时 ask → 数据研究员 data_request）
   │    → 风控研究员 pre_selection（risk.analyze；必要时 ask → data_request）
   │    → 运行时按量化排序选择风控通过的候选并冻结
   │    → 报告编辑员 advice_report（含 SVG/CSV 附件）
   └─ 有参考基金：
        → 组合模拟研究员 2 simulation_2（参考基金权重拟合）
        → 组合模拟研究员 3 simulation_3（参考基金行业/策略 + 用户股票池）
        → 研究员 2/3 discussion（排序、投票）
        → 风控研究员 pre_selection（risk.analyze；必要时 ask → data_request）
        → 运行时按讨论排序选择风控通过的候选并冻结
        → 报告编辑员 advice_report（含相对参考基金偏离图与 CSV）
```

规则：

- 无参考基金时不启动研究员 1/2/3；未提供可用资金默认最多 8 只，提供资金时按资金档位默认约 5/8/12/20 只，任何情况下不超过 30 只；用户明确指定持有数量时以用户要求为准（1–30 只）。
- 有参考基金时同时激活研究员 2 和 3；该分支沿用参考基金完整持仓/行业股票池，不套用“默认 8 只 / 最多 30 只”规则，参考基金持有超过 30 只股票时候选可能相应超过 30 只。
- 未给股票代码且没有参考基金时使用默认沪深300成分样本池；有参考基金且未给股票池时，研究员 2 使用参考基金完整持仓，研究员 3 优先使用用户股票池，否则使用参考基金完整持仓。
- 量化研究研究员在 `stock_selection`/`factor_research`、风控研究员在 `pre_selection` 输出 `status=needs_more_data` + `ask` 时，运行时调用数据适配器补充快照，由数据研究员在 `data_request` 阶段审查，再重跑该角色；每个阶段最多 3 轮。支持 `benchmark_index`、`price_history`、`valuation`、`fundamentals`、`stock_metadata`、`extra_symbols`、`fund_nav`；`factor_model` 不在当前支持的数据集内，若被请求会显式返回 unsupported。
- 自主策略建议版本不进入当前日频残差 `monitor`；`monitor` 仅支持 `fund_shadow` 冻结版本。

## 4. 统一沙盒与工具结果

- 一次研究运行对应一个统一沙盒工作区；所有 Agent 共享只读数据快照、运行时工具服务和虚拟账本，不按 Agent 各复制一套数据。
- 数据快照只读；候选、决策、报告和日志通过运行时授权的服务写入。
- Agent 不直接访问外网、真实券商账户、API Key、宿主文件系统或不受限的 shell。
- 冻结由运行时在风控完成后执行：基金模拟与自主策略均由运行时选择风控通过的排序靠前候选并创建版本、登记虚拟账本；角色不能自行冻结或改写账本。
- 当前运行环境不提供原生工具调用协议。组合研究员进入 `anchor_check`/`simulation_2`/`simulation_3`/`discussion` 前，由运行时预先执行确定性候选构建与沙盒评估工具，把候选池、约束检查和指标写入 `TOOL_RESULTS`；量化研究研究员在 `stock_selection` 前收到 `SELECTION_BASELINE`/`AVAILABLE_FIELDS`，在 `factor_research` 前收到 `factor.mining` 的 `TOOL_RESULTS`；风控研究员在 `pre_selection` 前收到 `risk.analyze` 结果。候选来自工具结果时，角色只能从工具候选池中选择/排序并解释，不得手改权重或指标；最终权重、指标和约束由运行时沙盒重算。
- 量化计算由预注册的沙盒入口在独立 subprocess 中执行（受限 cwd、超时、干净环境和密钥剔除）；当前不要求 Agent 现场生成代码。若未来允许 Agent 生成并执行代码，应使用单独的受限执行容器：只读挂载、无外网或白名单网络、无密钥、非 root、CPU/内存/超时限制、每轮独立临时目录。
- 量化/风控角色缺少必要数据时可输出 `status=needs_more_data` 和 `ask`；运行时调用数据适配器补充快照，由数据研究员在 `data_request` 阶段审查后重跑该角色。

## 5. LLM API 配置

LLM 全部由使用者配置，运行时只要求 OpenAI 兼容的聊天接口：

```text
base_url: 用户配置
model:    用户配置
api_key:  用户配置（只放运行时密钥存储，不进沙盒 prompt）
```

### 参数传递规则（重要）

**不要强制传入 `temperature`、`top_p`、`top_k`、`presence_penalty`、`frequency_penalty`、`max_tokens`、`max_completion_tokens`、`seed`、`stop`、`reasoning_effort`、`response_format`、`tool_choice`、`parallel_tool_calls`、`stream_options` 等可选参数。**

- 基础请求只发送 `model` 和 `messages`；用户显式配置的可选参数才透传；
- 不要把 `temperature=0` 作为“稳定输出”的默认值；稳定性来自固定流程、JSON 校验、重试和确定性计算工具；
- 如果使用会自动补默认参数的客户端封装，必须检查实际 request body，必要时绕过封装手动构造请求；
- 兼容端点可能拒绝未知字段或只接受固定采样参数，所以不要假设所有模型都接受同一组参数；
- 不依赖具体厂商扩展字段。若模型返回 `reasoning_content`，忽略它，只读取最终 `content` 中的 JSON。

最小 payload 示例：

```python
payload = {
    "model": cfg["model"],
    "messages": [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ],
}
payload.update(cfg.get("extra_params", {}))  # 仅用户显式配置的字段
```

### 工具调用与 JSON

- 当前适配层不向端点发送 `tools`、`tool_choice`、`response_format` 等字段；基础请求体只有 `model` 和 `messages`，除非用户通过 `LLM_EXTRA_PARAMS` 显式添加。
- Prompt 采用“文本 JSON”约定，工具结果由运行时执行后注入 `TOOL_RESULTS`；不要依赖原生 Function Calling 或 JSON mode。
- 校验失败时，将解析错误和字段缺失反馈给模型，最多修复重试 2 次；仍失败则把本次运行标为 `blocked`，不要无限循环。
- 网络错误、超时和限流按运行时策略重试（默认 2 次指数退避）；JSON 格式问题不等于网络错误。
- 使用 `system` + `user` 消息，不使用 `developer` 角色；如果某个端点不支持 system 角色，设置 `LLM_MERGE_SYSTEM=true` 由适配层合并到首条 user 消息。
- 不同模型/端点的 JSON 字段稳定性可能不同；本地 2026-12-21 的 009051 参考基金旧构建运行曾出现字段类型与多余字段校验失败，各经 1 次修复后成功，仍应以实际端点实测为准。

## 6. JSON 处理约定

- 每个角色只返回一个 JSON 对象，不要 Markdown 代码块；
- 解析器可以容忍模型偶尔包裹的代码围栏，但不应依赖它；
- 保存原始输出、解析结果、修复次数和校验错误，供课程展示与复盘；
- 任何 `needs_more_data`、`blocked`、候选不足、风控拒绝都必须让主流程显式处理，不能静默用默认值补齐；
- 所有指标、日期和证据都由输入提供，模型只做判断和解释；`quant_research_researcher`/`risk_researcher` 可用 `ask` 请求具体数据，不能编造。

## 7. MVP 边界与已知限制

- 支持两种 `task_mode`：`fund_shadow`（目标基金影子组合与残差监测）和 `portfolio_build`（用户投资意向或参考基金自主组合）。
- `fund_shadow`：锚定检查在阈值内时跳过 2/3 和风控并生成 `short_report`；有差异时研究员 2/3 提出候选、三人讨论投票、风控 `pre_selection`、运行时冻结并生成 `full_report`；冻结后不做日频再拟合。
- `portfolio_build`：无参考基金由 `quant_research_researcher` 通过 stock-selection + 因子挖掘构建（研究员 1/2/3 不参与），有参考基金时激活研究员 2/3 讨论；无参考基金未提供可用资金默认 8 只、最多 30 只，有参考基金分支不适用该规则。
- 研究总监在 `intake` 解析自然语言并在日频监测复核；主流程最终选优由运行时按排序和风控结论执行，旧 `decision` 阶段仅保留兼容。
- 风控有权整体拒绝候选；组合研究员、量化研究研究员和报告编辑员不能冻结版本或代替风控审批。
- 自主策略建议报告是研究性组合建议，不是基金真实持仓；`monitor` 仅支持 `fund_shadow` 冻结版本；模拟盘是虚拟资金账本，不接真实券商。
- 不把残差当作基金经理真实调仓的证明；输出仅用于教学研究，不构成投资建议。
- 已知限制：真实 LLM 仅完成过一次 009051 参考基金旧构建运行，2.0 无参考基金因子分支、`ask`、`risk.analyze` 与 SVG/CSV 尚未在真实 LLM 端点上完成端到端验收；因子 IC/ICIR 为 90 日短窗口样本内统计，未做行业/市值中性化、交易成本、拥挤度约束或独立样本外验证；跟踪指数识别、默认股票池、估值/财务 `ask` 的真实接口仍待复核；默认股票池取自当前时点沪深300成分股列表而非 `as_of` 历史时点，存在前视与样本选择偏差；内置指数别名有限，主题指数会回退中证500；可视化是静态 SVG/CSV；`factor_model` 数据集不受支持。

运行、配置与测试说明见项目根目录 `README.md` 与 `docs/PROJECT_HANDOFF.md`（2026-12-22 最终冻结快照 160 项离线测试通过）。
