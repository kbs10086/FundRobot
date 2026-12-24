# 多智能体基金研究、日频监测与自主策略投资组合建议系统（FundRobot V2.0.0）

版本：`2.0.0`

**FundRobot** 是一套面向中文 A 股投研场景的**本地多智能体基金持仓复现与股票策略构建系统**。系统以公开披露的基金定期报告、历史净值与个股前复权行情为依据，通过多角色协作、隔离 Python 量化沙盒计算和本地 SQLite 持久化，把原本依赖人工反复比对或容易出现幻觉的单轮大模型分析，升级为可复现、可审计、可持续跟踪的投研工作流。

## 核心功能与适用场景

系统提供两大核心研究模式，均通过本地命令行（`fund-shadow`）或可视化 Web 工作台（`Fund Shadow Studio`）运行：

1. **基金持仓模拟与日频监测（`fund_shadow`）**
   - **能做什么**：以目标基金在研究基准日（`as_of`）前已公开的最近一期完整持仓（中报或年报）作为锚点，结合回看窗口（默认 90 个交易日）内的基金净值与个股行情，判断基金是否存在显著调仓迹象；若偏离超出阈值，则启动多路线独立构造、交叉评审投票与风控审查，冻结最佳影子组合版本并输出研究报告与对比图表，随后可转入日频“买入持有”残差监测，持续追踪偏离与贡献来源。
   - **适合谁用**：希望跟踪主动权益类公募基金“持仓黑箱期”变化、复核季报间隙调仓线索的个人投资者、投研助理及金融课程学习者。
2. **自然语言自主策略研究（`portfolio_build`）**
   - **能做什么**：支持用户以一次性自然语言提出投资意向（如可用资金、目标行业、波动偏好、最多持股数，或指定模仿某只公募基金），由研究总监自动解析意图。不模仿基金时，由量化研究研究员完成选股条件转化、多因子评估与候选组合构建；指定参考基金时，则协同开展参考基金权重拟合与行业贴合模拟，最终输出含权重建议、风险说明与对比走势图的研究报告。
   - **适合谁用**：希望把口语化选股想法快速转化为结构化、可回测组合方案，或对照某只公募基金风格搭建模拟组合的研究者。

系统内置 **8 个职责分离的智能体角色**（研究总监、数据研究员、组合模拟研究员 1/2/3、量化研究研究员、风控研究员和报告编辑员），各角色职责与提示词详见 `prompts/mvp/README.md`；项目进度、架构设计与运维接手说明详见 `docs/PROJECT_HANDOFF.md`。

**适用边界声明**：本系统仅用于课程教学与研究，不连接真实券商，不执行实盘交易，不构成投资建议。监测残差仅反映影子组合与目标基金净值走势不一致，不能作为基金经理已调仓的直接证据。

## 安装

需要 Python 3.11 或更高版本。在项目根目录执行：

```bash
python -m pip install -e .
```

也可直接使用 `requirements.txt`：

```bash
python -m pip install -r requirements.txt
```

## 配置 OpenAI 兼容接口

复制 `.env.example` 为 `.env`，填写自己的模型接口配置：

```dotenv
LLM_BASE_URL=https://api.example.com/v1
LLM_MODEL=your-model-name
LLM_API_KEY=replace-with-your-key
LLM_MERGE_SYSTEM=false
LLM_TIMEOUT_SECONDS=120
LLM_NETWORK_RETRIES=3
LLM_EXTRA_PARAMS={}
FUND_SHADOW_DATA_DIR=./var
……
```

也可通过交互向导配置：

```bash
fund-shadow configure
```

CLI 会自动读取当前目录的 `.env`（进程环境变量优先）。API Key 仅用于 HTTP `Authorization` 请求头，不会写入提示词、审计记录或量化沙盒环境。

## 离线端到端演示

无需 API Key 或网络即可运行。演示采用内置的确定性教学数据，核心计算仍由真实 Python 子进程沙盒完成：

```bash
fund-shadow smoke --as-of 2026-12-18 --monitor-date 2026-12-21
```

默认输出位置：

- 数据库：`var/smoke/fund_shadow.db`
- 报告：`var/smoke/work/reports/<run_id>/`
- 沙盒目录：`var/smoke/work/sandbox/`

可通过 `--data-dir` 与 `--work-dir` 指定自定义目录。

## 本地 Web 工作台（影子研究台）

项目提供本地单用户交互工作台 **Fund Shadow Studio（影子研究台）**，与 CLI 共用同一 SQLite 数据库、研究引擎和离线演示数据：

```bash
fund-shadow web
# 指定端口、数据目录并自动打开浏览器
fund-shadow web --port 8765 --data-dir ./var --demo-data-dir ./var/smoke --open
```

Windows 下推荐直接使用启动脚本（自动定位 Python 环境与 `PYTHONPATH`，并在端口被占用时提示拒绝启动）：

```powershell
.\scripts\start-web.ps1
# 指定端口并自动打开浏览器
.\scripts\start-web.ps1 -Port 8770 -Open
# 若系统执行策略拦截本地脚本
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\start-web.ps1
```

服务默认监听 `http://127.0.0.1:8765/`，按 `Ctrl+C` 或关闭窗口即可停止（停止不会删除 SQLite 中已保存的运行记录、冻结版本和报告）。

### 数据源切换与界面功能

顶栏支持在**研究库**（`./var/fund_shadow.db`，真实 LLM 与行情研究）和**离线演示库**（`./var/smoke/fund_shadow.db`，无网络教学演示）之间一键切换，并提供 **`Ctrl+K` 快速跳转命令面板**、**实时任务进度停靠栏**以及**任务记录抽屉**（查看后台任务日志、状态、终止或清理记录）。

侧边栏按三大模块组织：

- **研究**：
  - **总览**：展示当前数据源下的运行统计、近期冻结版本与快捷入口。
  - **基金影子研究**：提交真实基金模拟任务、运行离线演示，或点击“仅预取数据”提前缓存行情（不调用 LLM、不写入研究库）。
  - **自主策略建议**：填写自然语言投资需求与补充条件（如资金、风险偏好、参考基金），后台异步生成策略建议报告。
- **组合**：
  - **冻结版本**：浏览已冻结的影子组合或建议组合版本，查看持仓构成、现金占比与代理资产分布，支持一键发起日频监测（仅针对基金影子版本）。
  - **日频监测**：执行并查看冻结版本在各交易日的净值跟踪、残差走势与预警评级（至少两个监测日自动绘制折线图）。
  - **报告中心**：在线阅读 Markdown 报告，直接预览或下载内嵌的 SVG 对比走势图与 CSV 底层数据。
- **治理**：
  - **审计复盘**：按运行与角色回溯调用记录、校验情况与关键事件。
  - **运行记录**：查看全部历史任务状态；运行详情页支持对中断/失败任务点击“继续运行”（断点续跑，不重复冻结版本），或对任意历史任务点击“再次研究”（回填原参数到表单），也支持记录清理与删除。

Web 工作台默认仅监听本机回环地址，无登录鉴权，页面与接口不读取或暴露 API Key；修改 `.env` 中的 LLM 配置后需重启服务生效。

## 命令行常用操作

如果终端无法直接识别 `fund-shadow`，将前缀替换为 `python -m fund_shadow`。不带子命令直接运行 `fund-shadow` 可进入交互菜单。

### 1. 基金持仓模拟与数据预取

```bash
# 仅预取并缓存行情数据（不调用 LLM）
fund-shadow sync --fund-code 000039 --as-of 2026-12-18

# 执行基金持仓模拟研究
fund-shadow research --fund-code 000039 --as-of 2026-12-20 --lookback-trading-days 90 --max-stock-weight 0.2
```

执行流程：研究总监校验请求 → 数据研究员构建研究快照 → 组合研究员 1 以最近一期完整披露持仓进行锚定校验（两项误差均在阈值内则直接冻结并输出 `short_report`）→ 存在显著偏离时进入研究员 2/3 并行模拟、讨论投票与风控审查 → 冻结最终版本并生成详细报告（附 `portfolio-vs-benchmark.svg` 与 `.csv`）。

### 2. 自主策略研究

```bash
# 自然语言直接发起（无参考基金时由量化研究研究员构建）
fund-shadow advise --request "我想用50万元投资银行和消费行业，偏好低波动、最多10只，不模仿基金" --as-of 2026-12-18

# 兼容结构化参数
fund-shadow advise --universe "600000,600036,601398" --strategy-template "低波动、分散" --investment-scope "银行与消费" --available-capital 500000 --volatility-tolerance "低"

# 指定模仿/参考某只公募基金（激活研究员 2 和 3 协同模拟）
fund-shadow advise --reference-fund-code 000039 --available-capital 500000 --volatility-tolerance "中" --as-of 2026-12-20
```

### 3. 日频监测与审计复盘

```bash
# 查看已冻结版本
fund-shadow versions

# 对基金影子冻结版本执行日频监测
fund-shadow monitor --version-id "VER-xxxx" --date 2026-12-21

# 查看指定运行的审计记录
fund-shadow audits --run-id "RUN-xxxx"
```

如使用自定义 `--data-dir` 运行，查询时传入相同的 `--data-dir` 即可。

## 多数据源回退与缓存机制

真实行情按以下优先级自动获取：

```text
本地缓存 → 东方财富 → 新浪 → 腾讯 → BaoStock（可选备用）
```

- 每次网络请求同时受最小间隔（`AKSHARE_REQUEST_INTERVAL_SECONDS`）和每分钟上限（`AKSHARE_MAX_CALLS_PER_MINUTE`）约束；缓存命中零等待。
- 触发 HTTP 429 或明确限流时，该数据源自动进入冷却期并切换至下一备用源。
- 每只股票成功获取后立即原子落盘，支持任务中断后逐股断点续取；无缓存且全部源失败时显式报错，绝不伪造行情。
- 每条行情与净值均记录数据来源标签，并在快照中保留来源溯源信息。
