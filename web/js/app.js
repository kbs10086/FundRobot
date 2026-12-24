import { icon, logoMark } from "./icons.js";
import { api, ApiError } from "./api.js";
import {
  esc,
  fmtPct,
  fmtNum,
  fmtMse,
  fmtMoney,
  fmtWan,
  fmtDate,
  fmtDateTime,
  fmtShortDate,
  fmtTime,
  isNumber,
  todayISO,
  addDays,
  nextWeekday,
  fileSize,
  statusLabel,
  toneForStatus,
  pill,
  STAGE_LABELS,
  REPORT_TYPE_LABELS,
  JOB_TYPE_LABELS,
  emptyState,
  allocationBar,
  toast,
  copyText,
  openDrawer,
  closeDrawer,
  confirmAction,
  lineChart,
} from "./ui.js";
import { renderMarkdown } from "./markdown.js";

const PROFILE_STORAGE_KEY = "fundshadow.profile.v1";
const NAV_GROUPS = [
  {
    label: "研究",
    items: [
      { id: "dashboard", label: "总览", icon: "dashboard", href: "#/dashboard" },
      { id: "research", label: "基金影子研究", icon: "research", href: "#/research" },
      { id: "advice", label: "自主策略建议", icon: "advice", href: "#/advice" },
    ],
  },
  {
    label: "组合",
    items: [
      { id: "versions", label: "冻结版本", icon: "versions", href: "#/versions" },
      { id: "monitor", label: "日频监测", icon: "monitor", href: "#/monitor" },
      { id: "reports", label: "报告中心", icon: "reports", href: "#/reports" },
    ],
  },
  {
    label: "治理",
    items: [
      { id: "audits", label: "审计复盘", icon: "audits", href: "#/audits" },
      { id: "runs", label: "运行记录", icon: "runs", href: "#/runs" },
    ],
  },
];

const REPORT_TONES = {
  full_report: "green",
  short_report: "blue",
  advice_report: "amber",
  daily_brief: "neutral",
};

const JOB_TYPE_ICONS = {
  research: "research",
  advise: "advice",
  demo_smoke: "spark",
  monitor: "monitor",
  resume: "play",
  sync: "database",
};

const METRIC_DEFS = [
  ["fit_rmse", "拟合 RMSE", "num"],
  ["validation_rmse", "验证 RMSE", "num"],
  ["tracking_error", "年化跟踪误差", "pct"],
  ["r_squared", "R²", "num"],
  ["turnover", "换手率", "pct"],
  ["max_stock_weight", "最大单票", "pct"],
  ["coverage", "数据覆盖率", "pct"],
  ["observation_count", "观察数", "int"],
  ["lookback_days", "回看交易日", "int"],
  ["shadow_total_return", "组合总收益", "pct"],
  ["fund_total_return", "基金总收益", "pct"],
  ["fit_return", "拟合窗收益", "pct"],
  ["validation_return", "验证窗收益", "pct"],
];

const state = {
  profile: loadStoredProfile(),
  health: null,
  lastJob: null,
  activeJob: null,
  pinnedJobId: null,
  jobs: [],
  jobHistoryTimer: null,
  jobHistoryToken: 0,
  route: { name: "dashboard", param: null, query: {} },
  currentRouteName: "dashboard",
  renderToken: 0,
  pendingNavigationRoute: null,
  submittingJob: false,
  pollingJobId: null,
  pollTimer: null,
  jobDockExpanded: true,
  jobDockDismissed: false,
  reportsSidebarCollapsed: false,
  reportFullscreen: false,
  versionSideCollapsed: false,
  researchForm: {
    fund_code: "000001",
    fund_name: "",
    as_of: todayISO(),
    lookback: 90,
    max_weight_pct: 20,
    capital_wan: 100,
  },
  adviceForm: {
    text: "",
    reference: "",
    universe: "",
    capital_wan: "",
    volatility: "",
    strategy: "",
    scope: "",
    notes: "",
    as_of: todayISO(),
    lookback: 90,
    max_weight_pct: 20,
  },
};

function $(selector, root = document) {
  return root.querySelector(selector);
}

function $$(selector, root = document) {
  return Array.from(root.querySelectorAll(selector));
}

function view() {
  return document.getElementById("view");
}

function loadStoredProfile() {
  try {
    return window.localStorage.getItem(PROFILE_STORAGE_KEY) === "demo" ? "demo" : "main";
  } catch {
    return "main";
  }
}

function storeProfile() {
  try {
    window.localStorage.setItem(PROFILE_STORAGE_KEY, state.profile);
  } catch {
    /* localStorage 不可用时不影响当前会话 */
  }
}

function isJobActive(job) {
  return Boolean(job && (job.status === "running" || job.status === "queued"));
}

function hasActiveJob() {
  return isJobActive(state.activeJob) || isJobActive(state.lastJob);
}

function jobTypeLabel(type) {
  return JOB_TYPE_LABELS[type] || type || "后台任务";
}

function jobTypeIcon(type) {
  return JOB_TYPE_ICONS[type] || "terminal";
}

function profileLabelFor(key = state.profile) {
  return state.health?.profiles?.[key]?.label || (key === "demo" ? "离线演示库" : "研究库");
}

function profileMeta(key = state.profile) {
  return state.health?.profiles?.[key] || { key, label: key, available: false, exists: false };
}

function runHref(runId) {
  return `#/runs/${encodeURIComponent(runId)}`;
}

function versionHref(versionId) {
  return `#/versions/${encodeURIComponent(versionId)}`;
}

function reportHref(reportId) {
  return `#/reports/${encodeURIComponent(reportId)}`;
}

function auditHref(runId) {
  return runId ? `#/audits?run=${encodeURIComponent(runId)}` : "#/audits";
}

function pageHeader(kicker, title, desc, actions = "") {
  return `<header class="page-head">
    <div>
      <div class="page-kicker">${esc(kicker)}</div>
      <h1>${esc(title)}</h1>
      ${desc ? `<p class="page-desc">${esc(desc)}</p>` : ""}
    </div>
    ${actions ? `<div class="page-actions">${actions}</div>` : ""}
  </header>`;
}

function callout(type, text, iconName = "info") {
  return `<div class="callout callout-${type}">${icon(iconName, 17)}<div>${text}</div></div>`;
}

function reportPill(type) {
  return `<span class="pill pill-${REPORT_TONES[type] || "neutral"}"><i class="pill-dot"></i>${esc(
    REPORT_TYPE_LABELS[type] || type,
  )}</span>`;
}

function reportMetricValue(definition, value) {
  const [_key, _label, kind] = definition;
  if (value === null || value === undefined) return "—";
  if (kind === "pct") return fmtPct(value, 2, true);
  if (kind === "int") return String(value);
  return fmtNum(value, 4);
}

function autoWindow(asOf) {
  const validation_end = asOf;
  const validation_start = addDays(validation_end, -29);
  const fit_end = addDays(validation_start, -1);
  const fit_start = addDays(fit_end, -59);
  return {
    validation_start,
    validation_end,
    fit_start,
    fit_end,
    monitor_start: nextWeekday(asOf),
  };
}

function allocationSegmentsFromSummary(version) {
  const top = (version.top_holdings || []).slice(0, 4);
  const segments = top.map((holding, index) => ({
    label: holding.symbol,
    weight: holding.weight,
    tone: index + 1,
  }));
  const covered = top.reduce((sum, holding) => sum + Number(holding.weight || 0), 0);
  const other = Math.max(0, 1 - Number(version.cash_weight || 0) - covered);
  if (other > 0.0005) {
    segments.push({ label: "其他股票 / 资产", weight: other, tone: "other" });
  }
  segments.push({ label: "现金", weight: Number(version.cash_weight || 0), tone: "cash" });
  return segments;
}

function allocationLegend(segments) {
  return `<div class="alloc-legend">${segments
    .filter((item) => Number(item.weight) > 0.0005)
    .map(
      (item) =>
        `<span class="legend-item"><span class="legend-swatch seg-${item.tone}"></span><strong>${fmtPct(item.weight)}</strong> ${esc(item.label)}</span>`,
    )
    .join("")}</div>`;
}

function busyButtonAttributes(baseDisabled = false) {
  return `data-busy-button="true" data-base-disabled="${baseDisabled ? "true" : "false"}"${
    baseDisabled || hasActiveJob() || state.submittingJob ? " disabled" : ""
  }`;
}

function syncBusyButtons() {
  const busy = state.submittingJob || hasActiveJob();
  $$("[data-busy-button]").forEach((button) => {
    if (button.dataset.baseDisabled === "true") {
      button.disabled = true;
    } else {
      button.disabled = busy;
    }
  });
}

function renderSkeleton() {
  view().innerHTML = `<div class="skeleton-page" aria-hidden="true">
    <div class="skeleton skeleton-hero"></div>
    <div class="skeleton-row">
      <div class="skeleton skeleton-card"></div>
      <div class="skeleton skeleton-card"></div>
      <div class="skeleton skeleton-card"></div>
      <div class="skeleton skeleton-card"></div>
    </div>
    <div class="skeleton-main">
      <div class="skeleton skeleton-panel"></div>
      <div class="skeleton skeleton-panel"></div>
    </div>
  </div>`;
}

function renderRouteError(route, error, token) {
  if (token !== state.renderToken) return;
  const message = error instanceof ApiError ? error.message : "页面加载失败，请稍后重试。";
  const backLinks = {
    versions: { href: "#/versions", label: "返回冻结版本" },
    reports: { href: "#/reports", label: "返回报告中心" },
    runs: { href: "#/runs", label: "返回运行记录" },
    audits: { href: "#/audits", label: "返回审计复盘" },
  };
  const back = backLinks[route.name];
  view().innerHTML = `<div class="page error-page">
    <div class="card error-card">
      <div class="error-icon">${icon("alertTriangle", 24)}</div>
      <div class="eyebrow">REQUEST FAILED</div>
      <h1>这一页暂时没有加载出来</h1>
      <p>${esc(message)}</p>
      <div class="error-actions">
        <button class="btn btn-primary" type="button" data-retry-route>${icon("refresh", 16)}重新加载</button>
        ${back ? `<a class="btn btn-outline" href="${back.href}">${esc(back.label)}</a>` : ""}
        <a class="btn btn-quiet" href="#/dashboard">回到总览</a>
      </div>
    </div>
  </div>`;
}

function parseRoute() {
  const raw = window.location.hash.replace(/^#\/?/, "");
  const [pathPart, queryPart = ""] = raw.split("?");
  let segments;
  try {
    segments = pathPart.split("/").filter(Boolean).map((item) => decodeURIComponent(item));
  } catch {
    segments = pathPart.split("/").filter(Boolean);
  }
  const query = {};
  for (const [key, value] of new URLSearchParams(queryPart).entries()) {
    query[key] = value;
  }
  return {
    name: segments[0] || "dashboard",
    param: segments[1] || null,
    segments,
    query,
  };
}

function routeKnown(name) {
  return ["dashboard", "research", "advice", "versions", "monitor", "reports", "audits", "runs"].includes(name);
}

function buildNav() {
  $("#nav").innerHTML = NAV_GROUPS.map(
    (group) => `<div class="nav-group">
      <div class="nav-kicker">${esc(group.label)}</div>
      ${group.items
        .map(
          (item) =>
            `<a class="nav-link" href="${item.href}" data-nav="${item.id}">${icon(item.icon, 18)}<span>${esc(item.label)}</span></a>`,
        )
        .join("")}
    </div>`,
  ).join("");
  updateNavActive();
}

function updateNavActive() {
  $$(".nav-link").forEach((link) => {
    link.classList.toggle("active", link.dataset.nav === state.currentRouteName);
  });
}

function updateBreadcrumbs(route) {
  const crumbs = [{ label: "工作台", href: "#/dashboard" }];
  const labels = {
    dashboard: "总览",
    research: "基金影子研究",
    advice: "自主策略建议",
    versions: "冻结版本",
    monitor: "日频监测",
    reports: "报告中心",
    audits: "审计复盘",
    runs: "运行记录",
  };
  if (route.name !== "dashboard") {
    if (labels[route.name]) {
      const detailRoutes = ["versions", "reports", "runs"];
      if (route.param && detailRoutes.includes(route.name)) {
        crumbs.push({ label: labels[route.name], href: `#/${route.name}` });
        crumbs.push({
          label: route.name === "runs" ? route.param : route.name === "reports" ? "报告详情" : "版本详情",
        });
      } else {
        crumbs.push({ label: labels[route.name] || route.name });
      }
    } else {
      crumbs.push({ label: "未找到页面" });
    }
  } else {
    crumbs.push({ label: "总览" });
  }
  $("#crumbs").innerHTML = crumbs
    .map((crumb, index) => {
      const last = index === crumbs.length - 1;
      const part = crumb.href
        ? `<a href="${crumb.href}">${esc(crumb.label)}</a>`
        : `<span class="crumb-current">${esc(crumb.label)}</span>`;
      return index === 0 ? part : `<span class="crumb-sep">/</span>${part}`;
    })
    .join("");
}

function updateSourceSwitch() {
  const host = $("#sourceSwitch");
  if (!host) return;
  host.innerHTML = ["main", "demo"]
    .map((key) => {
      const profile = state.health?.profiles?.[key];
      const label = profile?.label || (key === "main" ? "研究库" : "离线演示");
      const available = profile?.available;
      const title =
        key === "main" && state.health && !state.health.llm?.configured
          ? "真实引擎未配置；仍可浏览已有记录"
          : profile?.description || "";
      return `<button type="button" data-profile="${key}" class="${
        state.profile === key ? "active" : ""
      }" title="${esc(title)}" aria-pressed="${state.profile === key}">
        <i class="source-dot ${available ? "on" : ""}"></i>${esc(key === "demo" ? "离线演示" : label)}
      </button>`;
    })
    .join("");
}

function updateJobIndicator() {
  const host = $("#jobIndicator");
  if (!host) return;
  const job = isJobActive(state.activeJob)
    ? state.activeJob
    : isJobActive(state.lastJob)
      ? state.lastJob
      : null;
  if (!job) {
    host.hidden = true;
    host.innerHTML = "";
    return;
  }
  host.hidden = false;
  host.innerHTML = `<span class="spinner"></span><span>任务运行中 · ${esc(
    job.stage_label || STAGE_LABELS[job.stage] || "处理中",
  )}</span>`;
}

function updateChrome() {
  const version = state.health?.version;
  if (version) {
    const label = $("#versionLabel");
    if (label) label.textContent = version;
  }
  updateSourceSwitch();
  updateJobIndicator();
  updateNavActive();
  renderJobDock();
}

function renderJobDock() {
  const dock = $("#jobDock");
  if (!dock) return;
  const job = state.lastJob;
  if (!job || state.jobDockDismissed) {
    dock.hidden = true;
    dock.innerHTML = "";
    return;
  }
  dock.hidden = false;
  dock.classList.toggle("collapsed", !state.jobDockExpanded);
  const active = isJobActive(job);
  const completed = job.status === "completed";
  const cancelled = job.status === "cancelled";
  const toneClass = active ? "running" : completed ? "completed" : "failed";
  const statusIcon = active
    ? '<span class="spinner"></span>'
    : completed
      ? icon("check", 17)
      : icon("alertTriangle", 17);
  const result = job.result || {};
  const logs = (job.logs || []).slice(-60);
  const resultLinks = [];
  // 数据预取不产生运行记录，不提供“运行详情”入口；其余任务优先使用 result.run_id，失败时退回 job.run_id。
  const runId = job.type === "sync" ? "" : result.run_id || job.run_id || "";
  if (runId) {
    resultLinks.push(
      `<a class="btn dock-btn-lime" href="${runHref(runId)}">查看运行详情 ${icon("arrowRight", 13)}</a>`,
    );
  }
  if (job.type === "monitor" && result.version_id) {
    resultLinks.push(
      `<a class="btn dock-btn-light" href="#/monitor?version=${encodeURIComponent(result.version_id)}">查看监测记录</a>`,
    );
  }
  if (result.report_ids?.[0]) {
    resultLinks.push(
      `<a class="btn dock-btn-light" href="${reportHref(result.report_ids[0])}">打开报告</a>`,
    );
  }
  const cancelBtnHtml = active
    ? `<button class="btn dock-btn-danger" type="button" data-job-cancel="${esc(job.id)}" ${
        job.cancel_requested ? "disabled" : ""
      }>${icon("stop", 13)}${job.cancel_requested ? "正在终止…" : "终止任务"}</button>`
    : "";
  const lastStage = job.stage_label || STAGE_LABELS[job.stage] || job.stage || "等待启动";
  const progress = active
    ? `<div class="dock-progress"><span></span></div>
       <div class="dock-stage"><span>${job.cancel_requested ? "正在安全终止" : "当前阶段"}</span><strong>${esc(lastStage)}</strong></div>`
    : `<div class="dock-stage"><span>${completed ? "任务已完成" : cancelled ? "任务已提前终止" : "任务未完成"}</span><strong>${esc(
        cancelled ? "已完成阶段已保留" : job.error ? "需要查看日志" : jobTypeLabel(job.type),
      )}</strong></div>`;
  const syncSummaryHtml = renderSyncSummary(job, completed);
  dock.innerHTML = `<div class="dock-head" data-job-toggle>
      <span class="dock-status-icon ${toneClass}">${statusIcon}</span>
      <span class="dock-head-copy">
        <span class="dock-kicker">${icon(jobTypeIcon(job.type), 11)}<span>${
          active ? (job.cancel_requested ? "STOPPING" : "TASK RUNNING") : completed ? "TASK COMPLETE" : cancelled ? "TASK CANCELLED" : "TASK FAILED"
        } · ${esc(jobTypeLabel(job.type))}</span></span>
        <span class="dock-title">${esc(job.title || "后台任务")}</span>
      </span>
      <button class="dock-toggle" type="button" data-job-toggle aria-label="${state.jobDockExpanded ? "收起任务面板" : "展开任务面板"}">
        ${icon("chevronDown", 17)}
      </button>
    </div>
    <div class="dock-body">
      ${progress}
      ${syncSummaryHtml}
      <div class="dock-logs" aria-live="polite">
        ${
          logs.length
            ? logs
                .map(
                  (line) =>
                    `<div class="dock-log-line ${esc(line.level || "info")}"><time>${esc(
                      fmtTime(line.time),
                    )}</time><span>${esc(line.message)}</span></div>`,
                )
                .join("")
            : `<div class="dock-log-line"><span>${active ? "等待日志输出…" : "没有更多日志"}</span></div>`
        }
      </div>
      ${job.error ? `<div class="dock-error">${esc(job.error)}</div>` : ""}
      <div class="dock-actions">
        ${cancelBtnHtml}
        ${resultLinks.join("")}
        <button class="btn dock-btn-light" type="button" data-job-dismiss>${
          active ? "隐藏面板" : "关闭"
        }</button>
      </div>
    </div>`;
  const logBox = $(".dock-logs", dock);
  if (logBox) logBox.scrollTop = logBox.scrollHeight;
}

function renderSyncSummary(job, completed) {
  if (!job || job.type !== "sync" || !completed) return "";
  const summary = job.result?.summary;
  if (!summary || typeof summary !== "object") return "";
  const parts = [];
  if (isNumber(summary.symbols)) parts.push(`股票 ${Number(summary.symbols)} 只`);
  if (isNumber(summary.holdings)) parts.push(`持仓 ${Number(summary.holdings)} 只`);
  if (isNumber(summary.price_bars)) parts.push(`行情 ${Number(summary.price_bars)} 条`);
  if (isNumber(summary.nav_points)) parts.push(`净值 ${Number(summary.nav_points)} 条`);
  if (isNumber(summary.coverage)) parts.push(`覆盖率 ${fmtPct(summary.coverage, 1)}`);
  const meta = [
    summary.task_mode === "fund_shadow"
      ? "基金影子"
      : summary.task_mode === "portfolio_build"
        ? "自主策略"
        : summary.task_mode,
    summary.as_of ? `基准日 ${fmtDate(summary.as_of)}` : "",
    summary.source ? `来源 ${summary.source}` : "",
  ]
    .filter(Boolean)
    .map((item) => esc(String(item)))
    .join(" · ");
  const warnings = Array.isArray(summary.warnings) ? summary.warnings.filter(Boolean) : [];
  return `<div class="dock-summary">
    <div class="dock-summary-title">${icon("database", 14)}<span>数据预取完成，已写入本地缓存</span></div>
    ${
      parts.length
        ? `<div class="dock-summary-chips">${parts
            .map((part) => `<span class="dock-summary-chip">${esc(part)}</span>`)
            .join("")}</div>`
        : ""
    }
    ${meta ? `<div class="dock-summary-meta">${meta}</div>` : ""}
    ${
      warnings.length
        ? `<div class="dock-summary-warn">${warnings
            .slice(0, 3)
            .map((item) => `提示：${esc(String(item))}`)
            .join("<br/>")}${warnings.length > 3 ? `<br/>另有 ${warnings.length - 3} 条提示，详见研究运行中的数据快照。` : ""}</div>`
        : ""
    }
  </div>`;
}

function openJobDock({ expanded = true } = {}) {
  state.jobDockDismissed = false;
  if (expanded) state.jobDockExpanded = true;
  renderJobDock();
}

async function refreshHealth() {
  const health = await api.health();
  state.health = health;
  return health;
}

async function refreshJobs() {
  const profile = state.profile;
  const data = await api.jobs(profile);
  if (profile === state.profile) {
    state.jobs = Array.isArray(data?.jobs) ? data.jobs : [];
  }
  return data;
}

function stopJobHistoryPolling() {
  if (state.jobHistoryTimer) window.clearTimeout(state.jobHistoryTimer);
  state.jobHistoryTimer = null;
  state.jobHistoryToken += 1;
}

function isJobHistoryOpen() {
  const layer = $("#drawerLayer");
  if (!layer || layer.hidden) return false;
  return Boolean($("#jobHistoryList"));
}

function jobHistoryLoadingHtml() {
  return `<div class="job-history-loading"><span class="spinner"></span><span>正在读取任务记录…</span></div>`;
}

function jobHistoryItemHtml(job) {
  const result = job.result || {};
  const logs = Array.isArray(job.logs) ? job.logs : [];
  const completed = job.status === "completed";
  const active = isJobActive(job);
  const runId = result.run_id || job.run_id || "";
  const reportId = Array.isArray(result.report_ids) ? result.report_ids[0] : "";
  const links = [];
  if (runId) {
    links.push(
      `<a class="btn btn-outline btn-sm" href="${runHref(runId)}">${icon("runs", 14)}运行详情</a>`,
    );
  }
  if (reportId) {
    links.push(
      `<a class="btn btn-outline btn-sm" href="${reportHref(reportId)}">${icon("reports", 14)}报告</a>`,
    );
  }
  if (job.type === "monitor" && result.version_id) {
    links.push(
      `<a class="btn btn-outline btn-sm" href="#/monitor?version=${encodeURIComponent(result.version_id)}">${icon(
        "monitor",
        14,
      )}监测记录</a>`,
    );
  }
  const finishText = job.finished_at
    ? `完成 ${fmtDateTime(job.finished_at)}`
    : active
      ? "尚未完成"
      : completed
        ? "完成时间未记录"
        : "未完成";
  return `<article class="job-history-item" data-job-id="${esc(job.id)}">
    <div class="job-history-head">
      ${pill(job.status, job.status_label || statusLabel(job.status))}
      <span class="job-history-type">${icon(jobTypeIcon(job.type), 13)}${esc(jobTypeLabel(job.type))}</span>
      <span class="job-history-source">${esc(profileLabelFor(job.profile))}</span>
      <span class="job-history-id">${esc(job.id)}</span>
    </div>
    <h3 class="job-history-title">${esc(job.title || "后台任务")}</h3>
    <div class="job-history-meta">
      <span>${icon("clock", 12)}创建 ${esc(fmtDateTime(job.created_at))}</span>
      <span>${icon("check", 12)}${esc(finishText)}</span>
      <span>${icon("terminal", 12)}${logs.length} 条日志</span>
      ${job.stage_label ? `<span>${esc(job.stage_label)}</span>` : ""}
    </div>
    ${
      job.error
        ? `<div class="job-history-error">${icon("alertTriangle", 14)}<span>${esc(job.error)}</span></div>`
        : ""
    }
    <div class="job-history-actions">
      <button class="btn btn-outline btn-sm" type="button" data-job-view="${esc(job.id)}" aria-label="查看日志：${esc(
        job.title || "后台任务",
      )}">${icon("terminal", 14)}查看日志</button>
      ${
        active
          ? `<button class="btn btn-danger-soft btn-sm" type="button" data-job-cancel="${esc(job.id)}" ${
              job.cancel_requested ? "disabled" : ""
            }>${icon("stop", 13)}${job.cancel_requested ? "正在终止…" : "终止任务"}</button>`
          : ""
      }
      ${links.join("")}
    </div>
  </article>`;
}

function renderJobHistory(data) {
  const host = $("#jobHistoryList");
  if (!host) return;
  const jobs = Array.isArray(data?.jobs) ? data.jobs : [];
  state.jobs = jobs;
  const activeJob = data?.active_job || jobs.find(isJobActive) || null;
  const scope = $("#jobHistoryScope");
  if (scope) {
    scope.innerHTML = `当前数据源：<strong>${esc(profileLabelFor(state.profile))}</strong> · 共 ${jobs.length} 条${
      activeJob ? " · 有任务正在执行" : ""
    }`;
  }
  const refreshBtn = $("[data-job-refresh]");
  if (refreshBtn) refreshBtn.disabled = false;
  if (!jobs.length) {
    host.innerHTML = emptyState({
      iconName: "clock",
      title: "当前数据源还没有后台任务",
      text: "提交研究、策略建议、日频监测、恢复运行或数据预取任务后，记录会出现在这里；重启本地服务后列表会清空。",
    });
    scheduleJobHistoryRefresh(false);
    return;
  }
  host.innerHTML = `<div class="job-history-list">${jobs.map(jobHistoryItemHtml).join("")}</div>`;
  scheduleJobHistoryRefresh(Boolean(activeJob || jobs.some(isJobActive)));
}

function scheduleJobHistoryRefresh(active) {
  if (state.jobHistoryTimer) window.clearTimeout(state.jobHistoryTimer);
  state.jobHistoryTimer = null;
  if (!active) return;
  state.jobHistoryTimer = window.setTimeout(async () => {
    state.jobHistoryTimer = null;
    if (!isJobHistoryOpen()) return;
    await loadJobHistory({ silent: true });
  }, 2000);
}

async function loadJobHistory({ silent = false } = {}) {
  const host = $("#jobHistoryList");
  if (!host) return;
  if (!silent && state.jobHistoryTimer) {
    window.clearTimeout(state.jobHistoryTimer);
    state.jobHistoryTimer = null;
  }
  const profileAtRequest = state.profile;
  state.jobHistoryToken += 1;
  const token = state.jobHistoryToken;
  if (!silent) host.innerHTML = jobHistoryLoadingHtml();
  try {
    const data = await refreshJobs();
    if (token !== state.jobHistoryToken || !isJobHistoryOpen() || profileAtRequest !== state.profile) return;
    renderJobHistory(data);
  } catch (error) {
    if (token !== state.jobHistoryToken || !isJobHistoryOpen() || profileAtRequest !== state.profile) return;
    if (silent) {
      scheduleJobHistoryRefresh(true);
      return;
    }
    const message = error instanceof ApiError ? error.message : "无法读取任务记录，请稍后重试";
    host.innerHTML = callout("danger", `<strong>任务记录读取失败：</strong>${esc(message)}`, "alertTriangle");
    const scope = $("#jobHistoryScope");
    if (scope) scope.textContent = `当前数据源：${profileLabelFor(state.profile)} · 读取失败`;
    const refreshBtn = $("[data-job-refresh]");
    if (refreshBtn) refreshBtn.disabled = false;
  }
}

function openJobHistoryDrawer() {
  stopJobHistoryPolling();
  openDrawer({
    title: "任务记录",
    subtitle:
      "仅保留当前本地服务进程内最近的任务记录（最多 24 条），重启服务后清空；列表按当前数据源过滤。",
    content: `<div class="job-history-toolbar">
        <span class="job-history-scope" id="jobHistoryScope" aria-live="polite">当前数据源：<strong>${esc(
          profileLabelFor(),
        )}</strong></span>
        <button class="btn btn-outline btn-sm" type="button" data-job-refresh>${icon("refresh", 14)}刷新</button>
      </div>
      <div id="jobHistoryList">${jobHistoryLoadingHtml()}</div>`,
  });
  loadJobHistory();
}

async function init() {
  $("#brandMark").innerHTML = logoMark(42);
  $("#menuIcon").innerHTML = icon("menu", 20);
  const jobHistoryIcon = $("#jobHistoryIcon");
  if (jobHistoryIcon) jobHistoryIcon.innerHTML = icon("clock", 16);
  bindGlobalEvents();
  try {
    await refreshHealth();
    buildNav();
    buildSourceSwitchIfNeeded();
    updateChrome();
    const active = state.health?.active_job;
    let startedJobId = null;
    if (active && isJobActive(active)) {
      state.lastJob = active;
      state.activeJob = active;
      state.pinnedJobId = null;
      state.jobDockDismissed = false;
      state.jobDockExpanded = true;
      renderJobDock();
      updateJobIndicator();
      startJobPolling(active.id);
      startedJobId = active.id;
    }
    try {
      // 健康检查的 active_job 在个别时序下可能为空；再以任务列表兜底恢复轮询与任务面板。
      const data = await refreshJobs();
      const fallback = data?.active_job || (data?.jobs || []).find(isJobActive) || null;
      if (!startedJobId && fallback && isJobActive(fallback) && state.pollingJobId !== fallback.id) {
        state.lastJob = fallback;
        state.activeJob = fallback;
        state.pinnedJobId = null;
        state.jobDockDismissed = false;
        state.jobDockExpanded = true;
        renderJobDock();
        updateJobIndicator();
        startJobPolling(fallback.id);
      }
    } catch {
      /* 任务记录读取失败不阻断首屏 */
    }
    if (!window.location.hash) {
      window.history.replaceState(null, "", "#/dashboard");
    }
    await handleRoute();
  } catch (error) {
    renderRouteError(
      { name: "dashboard", param: null, query: {} },
      error instanceof ApiError
        ? error
        : new ApiError("无法连接本地服务，请确认 `fund-shadow web` 仍在运行。"),
      state.renderToken,
    );
  }
}

function buildSourceSwitchIfNeeded() {
  updateSourceSwitch();
}

async function handleRoute({ scroll = true } = {}) {
  closeSidebar();
  stopJobHistoryPolling();
  const drawer = $("#drawerLayer");
  if (drawer && !drawer.hidden) closeDrawer();
  const route = parseRoute();
  state.route = route;
  state.currentRouteName = routeKnown(route.name) ? route.name : route.name;
  updateBreadcrumbs(route);
  updateNavActive();
  state.renderToken += 1;
  const token = state.renderToken;
  renderSkeleton();
  if (scroll) window.scrollTo({ top: 0, behavior: "auto" });
  if (!routeKnown(route.name)) {
    renderRouteError(route, new ApiError("页面不存在"), token);
    return;
  }
  try {
    await PAGE_RENDERERS[route.name](route, token);
  } catch (error) {
    console.error(error);
    renderRouteError(
      route,
      error instanceof ApiError ? error : new ApiError(error?.message || "页面加载失败"),
      token,
    );
  }
}

function setView(html) {
  view().innerHTML = html;
}

async function setProfile(key) {
  if (!["main", "demo"].includes(key) || state.profile === key) return;
  state.profile = key;
  storeProfile();
  updateSourceSwitch();
  refreshJobs().catch(() => {
    /* 任务记录刷新失败不影响页面切换 */
  });
  toast(`已切换至${key === "demo" ? "离线演示库" : "研究库"}`, "info");
  await handleRoute({ scroll: false });
}

function openSidebar() {
  const sidebar = $("#sidebar");
  const scrim = $("#sidebarScrim");
  sidebar.classList.add("open");
  scrim.hidden = false;
}

function closeSidebar() {
  const sidebar = $("#sidebar");
  const scrim = $("#sidebarScrim");
  if (!sidebar || !scrim) return;
  sidebar.classList.remove("open");
  scrim.hidden = true;
}

function bindGlobalEvents() {
  window.addEventListener("hashchange", () => handleRoute());
  $("#menuBtn").addEventListener("click", openSidebar);
  $("#sidebarScrim").addEventListener("click", closeSidebar);
  $("#sourceSwitch").addEventListener("click", (event) => {
    const button = event.target.closest("[data-profile]");
    if (button) setProfile(button.dataset.profile);
  });
  $("#jobIndicator").addEventListener("click", () => {
    const active = isJobActive(state.activeJob)
      ? state.activeJob
      : isJobActive(state.lastJob)
        ? state.lastJob
        : null;
    if (active) {
      state.pinnedJobId = null;
      state.lastJob = active;
    }
    openJobDock({ expanded: true });
  });
  document.addEventListener("click", async (event) => {
    const target = event.target instanceof Element ? event.target : null;
    if (!target) return;
    const drawerBackdrop = target.closest("[data-drawer-backdrop]");
    if (drawerBackdrop) {
      stopJobHistoryPolling();
      closeDrawer();
      return;
    }
    const drawerClose = target.closest("[data-drawer-close]");
    if (drawerClose) {
      stopJobHistoryPolling();
      closeDrawer();
      return;
    }
    const jobHistoryButton = target.closest("#jobHistoryBtn, [data-open-job-history]");
    if (jobHistoryButton) {
      openJobHistoryDrawer();
      return;
    }
    const jobRefresh = target.closest("[data-job-refresh]");
    if (jobRefresh) {
      if (jobRefresh.disabled) return;
      jobRefresh.disabled = true;
      await loadJobHistory();
      return;
    }
    const jobView = target.closest("[data-job-view]");
    if (jobView) {
      const job = (state.jobs || []).find((item) => item.id === jobView.dataset.jobView);
      if (!job) {
        toast("任务记录已更新，请刷新后重试", "warning");
        return;
      }
      const active = isJobActive(job);
      const otherActive = isJobActive(state.activeJob) && state.activeJob.id !== job.id;
      stopJobHistoryPolling();
      state.jobDockDismissed = false;
      state.jobDockExpanded = true;
      if (active) {
        state.activeJob = job;
        state.pinnedJobId = null;
        state.lastJob = job;
      } else {
        state.pinnedJobId = otherActive ? job.id : null;
        state.lastJob = job;
      }
      closeDrawer();
      updateJobIndicator();
      renderJobDock();
      syncBusyButtons();
      if (active && state.pollingJobId !== job.id) {
        startJobPolling(job.id);
      } else if (otherActive && state.pollingJobId !== state.activeJob.id) {
        startJobPolling(state.activeJob.id);
      }
      return;
    }
    const drawerLink = target.closest('#drawerPanel a[href^="#"]');
    if (drawerLink) {
      stopJobHistoryPolling();
      closeDrawer();
      return;
    }
    const jobToggle = target.closest("[data-job-toggle]");
    if (jobToggle) {
      state.jobDockExpanded = !state.jobDockExpanded;
      renderJobDock();
      return;
    }
    const jobDismiss = target.closest("[data-job-dismiss]");
    if (jobDismiss) {
      state.jobDockDismissed = true;
      renderJobDock();
      return;
    }
    const profileJump = target.closest("[data-profile-jump]");
    if (profileJump) {
      await setProfile(profileJump.dataset.profileJump);
      return;
    }
    const retry = target.closest("[data-retry-route]");
    if (retry) {
      await handleRoute();
      return;
    }
    const openConfig = target.closest("[data-open-config]");
    if (openConfig) {
      openConfigDrawer();
      return;
    }
    const cancelJobButton = target.closest("[data-job-cancel]");
    if (cancelJobButton) {
      await handleCancelJob(cancelJobButton.dataset.jobCancel);
      return;
    }
    const resumeButton = target.closest('[data-action="resume-run"]');
    if (resumeButton) {
      await handleResumeRun(resumeButton.dataset.runId);
      return;
    }
    const rerunButton = target.closest('[data-action="rerun-run"]');
    if (rerunButton) {
      await handleRerunRun(rerunButton.dataset.runId);
      return;
    }
    const deleteRunButton = target.closest('[data-action="delete-run"]');
    if (deleteRunButton) {
      event.preventDefault();
      event.stopPropagation();
      await handleDeleteRun(deleteRunButton.dataset.runId, {
        redirect: deleteRunButton.dataset.redirect === "true",
      });
      return;
    }
    const deleteReportButton = target.closest('[data-action="delete-report"]');
    if (deleteReportButton) {
      await handleDeleteReport(deleteReportButton.dataset.reportId);
      return;
    }
    const deleteVersionButton = target.closest('[data-action="delete-version"]');
    if (deleteVersionButton) {
      await handleDeleteVersion(deleteVersionButton.dataset.versionId, {
        redirect: deleteVersionButton.dataset.redirect === "true",
      });
      return;
    }
    const clearAbnormalButton = target.closest('[data-action="clear-abnormal-runs"]');
    if (clearAbnormalButton) {
      await handleClearAbnormalRuns();
      return;
    }
    const copyTarget = target.closest("[data-copy-target]");
    if (copyTarget) {
      const source = document.querySelector(copyTarget.dataset.copyTarget);
      if (source) {
        const copied = await copyText(source.textContent.trim());
        toast(copied ? "已复制到剪贴板" : "复制失败，请手动选择文本", copied ? "success" : "error");
      }
      return;
    }
    const copyButton = target.closest("[data-copy-text]");
    if (copyButton) {
      const copied = await copyText(copyButton.dataset.copyText);
      toast(copied ? "已复制到剪贴板" : "复制失败，请手动选择文本", copied ? "success" : "error");
    }
  });
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    const drawer = $("#drawerLayer");
    if (drawer && !drawer.hidden) {
      stopJobHistoryPolling();
      closeDrawer();
      return;
    }
    closeSidebar();
  });
}

async function handleCancelJob(jobId) {
  if (!jobId) return;
  const confirmed = await confirmAction({
    title: "提前终止当前任务？",
    message:
      "系统会向正在执行的 Agent 发送终止信号，并在当前模型或数据请求完成后安全停止。已完成的阶段与历史记录会被保留，后续可继续运行或删除。",
    confirmLabel: "确认终止",
    tone: "danger",
  });
  if (!confirmed) return;
  try {
    const data = await api.cancelJob(jobId);
    const updated = data?.job;
    if (updated) {
      if (state.activeJob?.id === updated.id) state.activeJob = updated;
      if (state.lastJob?.id === updated.id) state.lastJob = updated;
    }
    updateChrome();
    toast("已发送终止信号，正在等待当前步骤安全停止…", "info");
    if (isJobHistoryOpen()) {
      await loadJobHistory({ silent: true });
    }
  } catch (error) {
    toast(error instanceof ApiError ? error.message : "终止任务失败", "error");
  }
}

async function handleDeleteRun(runId, { redirect = false } = {}) {
  if (!runId) return;
  const confirmed = await confirmAction({
    title: "删除这条运行记录？",
    message: `将从当前数据源（${profileLabelFor()}）永久删除运行 ${runId}，同时清理其关联的快照、候选、风控、审计日志、冻结版本与本地报告文件。此操作不可撤销。`,
    confirmLabel: "确认删除",
    tone: "danger",
  });
  if (!confirmed) return;
  try {
    await api.deleteRun(state.profile, runId);
    toast(`已删除运行记录 ${runId}`, "success");
    if (redirect) {
      window.location.hash = "#/runs";
    } else {
      await handleRoute({ scroll: false });
    }
  } catch (error) {
    toast(error instanceof ApiError ? error.message : "删除运行记录失败", "error");
  }
}

async function handleDeleteReport(reportId) {
  if (!reportId) return;
  const confirmed = await confirmAction({
    title: "删除这份报告？",
    message: `将从当前数据源（${profileLabelFor()}）删除报告 ${reportId} 及其本地 Markdown / 图表附件，关联的运行记录与冻结版本会保留。此操作不可撤销。`,
    confirmLabel: "确认删除",
    tone: "danger",
  });
  if (!confirmed) return;
  try {
    await api.deleteReport(state.profile, reportId);
    toast(`已删除报告 ${reportId}`, "success");
    window.location.hash = "#/reports";
    await handleRoute({ scroll: false });
  } catch (error) {
    toast(error instanceof ApiError ? error.message : "删除报告失败", "error");
  }
}

async function handleDeleteVersion(versionId, { redirect = false } = {}) {
  if (!versionId) return;
  const confirmed = await confirmAction({
    title: "删除这个冻结版本？",
    message: `将从当前数据源（${profileLabelFor()}）删除冻结版本 ${versionId} 及其虚拟账本与日频监测记录。关联的运行记录与报告会保留。此操作不可撤销。`,
    confirmLabel: "确认删除",
    tone: "danger",
  });
  if (!confirmed) return;
  try {
    await api.deleteVersion(state.profile, versionId);
    toast(`已删除冻结版本 ${versionId}`, "success");
    if (redirect) {
      window.location.hash = "#/versions";
    } else {
      await handleRoute({ scroll: false });
    }
  } catch (error) {
    toast(error instanceof ApiError ? error.message : "删除冻结版本失败", "error");
  }
}

async function handleClearAbnormalRuns() {
  const data = await api.runs(state.profile);
  const targets = (data.runs || []).filter((item) => ["failed", "blocked"].includes(item.status));
  if (!targets.length) {
    toast("当前没有失败或已阻断的运行记录", "info");
    return;
  }
  const confirmed = await confirmAction({
    title: `清理 ${targets.length} 条失败 / 阻断记录？`,
    message: `将永久删除当前数据源中全部 ${targets.length} 条失败或阻断的运行记录及其关联日志与未完成产物。此操作不可撤销。`,
    confirmLabel: "全部清理",
    tone: "danger",
  });
  if (!confirmed) return;
  let deleted = 0;
  let skipped = 0;
  for (const item of targets) {
    try {
      await api.deleteRun(state.profile, item.id);
      deleted += 1;
    } catch {
      skipped += 1;
    }
  }
  toast(
    skipped ? `已清理 ${deleted} 条异常记录，${skipped} 条因正在运行被跳过` : `已清理 ${deleted} 条异常运行记录`,
    deleted ? "success" : "warning",
  );
  await handleRoute({ scroll: false });
}

function openConfigDrawer() {
  const llm = state.health?.llm || { configured: false, missing: [] };
  const missing = llm.missing || [];
  const hasMissing = missing.length > 0;
  const content = `
    <div class="audit-drawer-section">
      ${
        llm.configured
          ? callout(
              "success",
              `<strong>真实引擎已配置。</strong>当前模型：<code>${esc(llm.model || "—")}</code>。若修改了配置，需要重启 Web 服务。</div>`,
              "check",
            )
          : callout(
              "warning",
              `<strong>真实引擎尚未就绪。</strong>缺少：${missing
                .map((key) => `\`${esc(key)}\``)
                .join("、")}。缺少配置时仍可浏览历史记录，并使用离线演示库。</div>`,
              "alertTriangle",
            )
      }
    </div>
    <div class="audit-drawer-section">
      <h3>配置真实 LLM 与数据源</h3>
      <p class="small muted" style="margin-top:8px;line-height:1.8">
        在项目根目录运行配置向导，写入当前目录的 <code>.env</code>。API Key 输入与输出均不回显，
        仅用于 HTTP Authorization 请求头，不会进入提示词、审计记录或沙盒环境。
      </p>
      <div class="cli-box">
        <div class="cli-box-head"><span>Terminal</span><button class="cli-copy" type="button" data-copy-text="fund-shadow configure">复制</button></div>
        <pre class="cli-command">fund-shadow configure</pre>
      </div>
    </div>
    <div class="audit-drawer-section">
      <h3>必须准备的配置</h3>
      <div class="note-list">
        <div class="note-row">LLM_BASE_URL：OpenAI 兼容接口地址</div>
        <div class="note-row">LLM_MODEL：模型名称</div>
        <div class="note-row">LLM_API_KEY：访问密钥</div>
        <div class="note-row">可选：AKSHARE_* 限流与缓存参数、ANCHOR_* / SIMULATION_* 阈值</div>
      </div>
    </div>
    <div class="audit-drawer-section">
      <h3>重新载入配置</h3>
      <p class="small muted" style="margin-top:8px;line-height:1.8">
        配置写入后，在运行 Web 服务的终端按 <code>Ctrl+C</code> 停止服务，再重新执行
        <code>fund-shadow web</code>。页面顶部的数据源指示点会重新显示真实引擎是否可用。
      </p>
      <div class="callout callout-info" style="margin-top:14px">${icon("lock", 17)}<div>页面不会读取或展示 API Key；配置状态接口只返回模型名称、接口地址与缺失项。</div></div>
    </div>`;
  openDrawer({
    title: "接入真实研究引擎",
    subtitle: "真实 LLM、AKShare 数据与 Python 沙盒的执行前置条件",
    content,
  });
}

async function startJobPolling(jobId) {
  if (state.pollTimer) window.clearTimeout(state.pollTimer);
  state.pollingJobId = jobId;
  let failures = 0;
  const poll = async () => {
    if (state.pollingJobId !== jobId) return;
    try {
      const job = await api.job(jobId);
      failures = 0;
      if (state.pollingJobId !== jobId) return;
      if (isJobActive(job)) state.activeJob = job;
      // 若用户正在任务记录中查看另一条旧任务的日志，不覆盖正在展示的旧任务。
      const pinnedOther = Boolean(
        state.pinnedJobId && state.lastJob?.id === state.pinnedJobId && state.pinnedJobId !== job.id,
      );
      if (!pinnedOther) state.lastJob = job;
      updateJobIndicator();
      renderJobDock();
      if (isJobActive(job)) {
        state.pollTimer = window.setTimeout(poll, 800);
      } else {
        state.pollingJobId = null;
        if (state.activeJob?.id === job.id) state.activeJob = null;
        await onJobSettled(job);
      }
    } catch (error) {
      if (state.pollingJobId !== jobId) return;
      if (error instanceof ApiError && error.status === 404) {
        state.pollingJobId = null;
        const previous = state.activeJob?.id === jobId ? state.activeJob : state.lastJob || {};
        if (state.activeJob?.id === jobId) state.activeJob = null;
        const pinnedOther = Boolean(state.pinnedJobId && state.pinnedJobId !== jobId);
        const lostJob = {
          ...previous,
          id: jobId,
          status: "failed",
          error: "任务状态已不可用，可能是本地服务重启。",
          logs: previous.logs || [],
          profile: previous.profile || state.profile,
          type: previous.type || "research",
          title: previous.title || "后台任务",
        };
        if (!pinnedOther) {
          state.lastJob = lostJob;
          state.pinnedJobId = null;
        }
        refreshJobs().catch(() => {
          /* 服务可能已重启，任务记录刷新失败不再额外提示 */
        });
        updateJobIndicator();
        renderJobDock();
        toast("任务状态丢失，请刷新页面查看最新记录", "warning");
        return;
      }
      failures += 1;
      if (failures >= 5) {
        state.pollingJobId = null;
        if (state.activeJob?.id === jobId) state.activeJob = null;
        updateJobIndicator();
        toast("无法获取任务进度，请检查本地服务是否仍在运行", "error");
        renderJobDock();
        return;
      }
      state.pollTimer = window.setTimeout(poll, 1500);
    }
  };
  poll();
}

async function onJobSettled(job) {
  const success = job.status === "completed";
  const pending = state.pendingNavigationRoute === state.currentRouteName;
  state.pendingNavigationRoute = null;
  const pinnedOther = Boolean(
    state.pinnedJobId && state.lastJob?.id === state.pinnedJobId && state.pinnedJobId !== job.id,
  );
  if (state.activeJob?.id === job.id) state.activeJob = null;
  if (!pinnedOther) {
    state.lastJob = job;
    state.pinnedJobId = null;
  } else if (state.pinnedJobId === job.id) {
    state.pinnedJobId = null;
  }
  // 成功时收起面板让结果页成为焦点；数据预取不跳转页面，保留展开以便查看摘要。
  if (success && !pinnedOther && job.type !== "sync") state.jobDockExpanded = false;
  try {
    await refreshHealth();
  } catch {
    /* 刷新健康状态失败不阻断结果页展示 */
  }
  try {
    await refreshJobs();
  } catch {
    /* 任务记录刷新失败不阻断结果页展示 */
  }
  updateChrome();
  syncBusyButtons();
  if (success) {
    const message =
      job.type === "sync"
        ? "数据预取完成，后续研究将复用本地缓存"
        : job.type === "resume"
          ? "恢复运行完成，已刷新运行详情"
          : "任务完成，结果已写入本地数据库";
    toast(message, "success");
  } else if (job.status === "cancelled") {
    toast("任务已提前终止，已完成阶段已保留", "info");
  } else {
    toast(`任务未完成：${job.error || "请查看任务日志"}`, "error");
  }
  if (pending) {
    if (state.profile !== job.profile) {
      state.profile = job.profile;
      storeProfile();
      updateSourceSwitch();
      refreshJobs().catch(() => {
        /* 切换数据源后任务记录刷新失败不阻断结果页展示 */
      });
    }
    if (job.type === "monitor" && job.result?.version_id) {
      const target = `#/monitor?version=${encodeURIComponent(job.result.version_id)}`;
      if (window.location.hash === target) {
        await handleRoute({ scroll: false });
      } else {
        window.location.hash = target;
      }
      return;
    }
    if (job.result?.run_id) {
      const target = runHref(job.result.run_id);
      if (window.location.hash === target) {
        await handleRoute({ scroll: false });
      } else {
        window.location.hash = target;
      }
      return;
    }
  }
  if (isJobHistoryOpen()) {
    await loadJobHistory({ silent: true });
    return;
  }
  const layer = $("#drawerLayer");
  if (layer && !layer.hidden) return;
  await handleRoute({ scroll: false });
}

async function launchJob(payload) {
  if (state.submittingJob) return false;
  if (hasActiveJob()) {
    toast("已有任务正在运行，请等待完成后再提交", "warning");
    openJobDock({ expanded: true });
    return false;
  }
  state.submittingJob = true;
  syncBusyButtons();
  try {
    const { job } = await api.startJob(payload);
    state.activeJob = job;
    state.pinnedJobId = null;
    state.lastJob = job;
    state.jobDockDismissed = false;
    state.jobDockExpanded = true;
    state.pendingNavigationRoute = state.currentRouteName;
    updateJobIndicator();
    renderJobDock();
    syncBusyButtons();
    refreshJobs().catch(() => {
      /* 任务记录刷新失败不影响任务执行 */
    });
    toast("任务已提交，正在本地后台执行", "info");
    startJobPolling(job.id);
    return true;
  } catch (error) {
    toast(error instanceof ApiError ? error.message : "提交任务失败", "error");
    return false;
  } finally {
    state.submittingJob = false;
    syncBusyButtons();
  }
}

function shellBadge(label, value) {
  return `<span class="chip"><strong>${esc(value)}</strong> ${esc(label)}</span>`;
}

/* ------------------------------------------------------------------ dashboard */
async function pageDashboard(route, token) {
  const data = await api.overview(state.profile);
  if (token !== state.renderToken) return;
  const counts = data.counts;
  const latestVersion = data.versions[0];
  const latestReport = data.reports[0];
  const hasRunning = counts.running_runs > 0;
  const runningAlert = hasRunning
    ? `<div class="inline-alert">${icon("alertTriangle", 18)}<div><strong>有 ${counts.running_runs} 个运行处于“运行中 / 已创建”状态。</strong> 这可能来自另一个仍在执行的进程，或是一次中断的历史记录；Web 页面不会在浏览时自动续跑，可进入运行详情点击“继续运行”从已完成阶段恢复。 <a class="text-link" href="#/runs">查看运行记录 ${icon("arrowRight", 13)}</a></div></div>`
    : "";
  let versionBlock = "";
  if (latestVersion) {
    const segments = allocationSegmentsFromSummary(latestVersion);
    const metrics = latestVersion.metrics || {};
    versionBlock = `<div class="card card-pad version-card">
      <div class="card-head">
        <div>
          <div class="eyebrow">LATEST FROZEN VERSION</div>
          <h2 style="margin-top:9px"><a class="version-title-link" href="${versionHref(latestVersion.id)}">${esc(
            latestVersion.title,
          )}</a></h2>
          <div class="version-meta">
            <span class="detail-id">${esc(latestVersion.id)}</span>
            <span class="chip">${esc(latestVersion.candidate_id)}</span>
            <span class="chip">截至 ${esc(fmtDate(latestVersion.as_of))}</span>
            <span class="chip">${latestVersion.stock_count} 只股票</span>
          </div>
        </div>
        <a class="section-link" href="${versionHref(latestVersion.id)}">查看权重明细 ${icon("arrowRight", 14)}</a>
      </div>
      ${allocationBar(segments)}
      ${allocationLegend(segments)}
      <div class="metric-grid">
        <div class="metric-card">
          <div class="metric-label">日收益 MSE</div>
          <div class="metric-value">${esc(fmtMse(metrics.daily_mse))}</div>
          <div class="metric-sub">窗口 ${esc(String(metrics.lookback_days ?? "—"))} 个交易日</div>
        </div>
        <div class="metric-card">
          <div class="metric-label">总收益差</div>
          <div class="metric-value">${esc(fmtPct(metrics.total_return_gap, 2, true))}</div>
          <div class="metric-sub">组合 − 目标 / 参考基金</div>
        </div>
        <div class="metric-card">
          <div class="metric-label">年化波动</div>
          <div class="metric-value">${esc(fmtPct(metrics.annualized_volatility, 1))}</div>
          <div class="metric-sub">历史窗口内</div>
        </div>
        <div class="metric-card">
          <div class="metric-label">最大回撤</div>
          <div class="metric-value">${esc(fmtPct(metrics.max_drawdown, 1))}</div>
          <div class="metric-sub">组合历史拟合</div>
        </div>
      </div>
      <div class="mini-holdings">
        ${(latestVersion.top_holdings || [])
          .slice(0, 3)
          .map(
            (holding) => `<div class="mini-holding">
              <div class="mini-holding-name"><span class="code-tag">${esc(holding.symbol)}</span><span>股票持仓</span></div>
              <div class="mini-holding-weight">${fmtPct(holding.weight, 2)}</div>
            </div>`,
          )
          .join("")}
        <div class="mini-holding">
          <div class="mini-holding-name"><span class="code-tag">CASH</span><span>现金及未披露仓位</span></div>
          <div class="mini-holding-weight">${fmtPct(latestVersion.cash_weight, 2)}</div>
        </div>
      </div>
    </div>`;
  } else {
    versionBlock = `<div class="card card-pad">${emptyState({
      iconName: "versions",
      title: "还没有冻结的组合版本",
      text: "完成一次基金影子研究或自主策略建议后，冻结组合与权重会出现在这里。",
      action: `<a class="btn btn-primary" href="#/research">${icon("play", 15)}开始一次影子研究</a>`,
    })}</div>`;
  }
  let runsBlock;
  if (data.runs.length) {
    runsBlock = data.runs
      .map((run) => {
        const tone = toneForStatus(run.status);
        const active = ["running", "created"].includes(run.status);
        return `<a class="list-row" href="${runHref(run.id)}">
          <span class="run-dot ${tone} ${active ? "pulse" : ""}"></span>
          <span class="run-row-main">
            <span class="run-row-title">${esc(run.title)}</span>
            <span class="run-row-meta"><span>${esc(run.stage_label || STAGE_LABELS[run.stage] || run.stage)}</span><span>${esc(
              run.subtitle,
            )}</span><span>${esc(fmtDateTime(run.created_at))}</span></span>
          </span>
          <span class="run-row-side">${icon("chevronRight", 16)}</span>
        </a>`;
      })
      .join("");
  } else {
    runsBlock = emptyState({
      iconName: "runs",
      title: "还没有研究运行",
      text: "可以从基金影子研究开始，或切换到离线演示库体验完整流程。",
    });
  }
  let reportBlock;
  if (latestReport) {
    reportBlock = `<div class="card report-spotlight">
      <div class="spot-top">
        ${reportPill(latestReport.type)}
        <span class="small muted">${esc(fmtDate(latestReport.created_at))}</span>
      </div>
      <h3>${esc(latestReport.title)}</h3>
      <p>${esc(latestReport.snippet)}</p>
      <div class="spot-foot">
        <span>${esc(latestReport.run_id)}</span>
        <a class="section-link" href="${reportHref(latestReport.id)}">阅读报告 ${icon("arrowRight", 14)}</a>
      </div>
    </div>`;
  } else {
    reportBlock = `<div class="card card-pad">${emptyState({
      iconName: "reports",
      title: "还没有报告",
      text: "报告会随研究完成自动写入本地数据库。",
    })}</div>`;
  }
  setView(`<div class="page">
    ${runningAlert}
    <section class="hero">
      <div class="hero-copy">
        <div class="eyebrow light">MULTI-AGENT FUND RESEARCH · 2.0</div>
        <h1>把基金的“黑箱”，<br><em>变成可验证的影子。</em></h1>
        <p>以公开披露持仓为锚，用共同交易日量化拟合偏差；或从一句投资意向出发，由多研究角色完成选股、因子检验、风控与报告。全部指标由运行时沙盒重算。</p>
        <div class="hero-actions">
          <a class="btn btn-lime btn-lg" href="#/research">${icon("play", 16)}开始影子研究</a>
          <a class="btn btn-ghost-light btn-lg" href="#/advice">描述投资意向 ${icon("arrowRight", 16)}</a>
        </div>
        <div class="hero-foot">
          <span>${icon("shield", 14)}8 个研究角色</span>
          <span>${icon("cpu", 14)}确定性沙盒计算</span>
          <span>${icon("database", 14)}SQLite 全程留存</span>
        </div>
      </div>
      <div class="hero-visual" aria-hidden="true">
        <div class="orbit">
          <span class="orbit-ring r1"></span><span class="orbit-ring r2"></span><span class="orbit-ring r3"></span>
          <span class="orbit-core"><strong>影子</strong><small>SHADOW</small></span>
          <span class="orbit-node n1">公开披露</span>
          <span class="orbit-node n2">多角色研究</span>
          <span class="orbit-node n3">风控复核</span>
          <span class="orbit-node n4">冻结账本</span>
        </div>
      </div>
    </section>

    <section class="stat-grid" aria-label="研究数据概览">
      <div class="card stat-card">
        <div class="stat-top"><span class="stat-label">研究运行</span><span class="stat-icon">${icon("runs", 18)}</span></div>
        <div class="stat-value">${counts.runs}</div>
        <div class="stat-foot"><span><strong>${counts.completed_runs}</strong> 完成</span><span><strong>${counts.failed_runs + counts.blocked_runs}</strong> 阻断 / 失败</span></div>
      </div>
      <div class="card stat-card">
        <div class="stat-top"><span class="stat-label">冻结组合</span><span class="stat-icon">${icon("versions", 18)}</span></div>
        <div class="stat-value">${counts.versions}</div>
        <div class="stat-foot"><span>最新截至 <strong>${esc(latestVersion ? fmtDate(latestVersion.as_of) : "—")}</strong></span></div>
      </div>
      <div class="card stat-card">
        <div class="stat-top"><span class="stat-label">报告资产</span><span class="stat-icon">${icon("reports", 18)}</span></div>
        <div class="stat-value">${counts.reports}</div>
        <div class="stat-foot"><span>Markdown + SVG / CSV 附件</span></div>
      </div>
      <div class="card stat-card">
        <div class="stat-top"><span class="stat-label">审计记录</span><span class="stat-icon">${icon("audits", 18)}</span></div>
        <div class="stat-value">${counts.audits}</div>
        <div class="stat-foot"><span>角色调用级追溯</span></div>
      </div>
    </section>

    <div class="dash-grid">
      <div class="stack">
        ${versionBlock}
        <div class="card card-pad">
          <div class="section-head">
            <div class="section-title">${icon("runs", 19)}近期运行</div>
            <a class="section-link" href="#/runs">全部记录 ${icon("arrowRight", 14)}</a>
          </div>
          <div class="list-rows">${runsBlock}</div>
        </div>
      </div>
      <div class="stack">
        ${reportBlock}
        <div class="card closure-card">
          <div class="eyebrow">HOW IT WORKS</div>
          <div class="section-title" style="margin-top:8px">研究闭环</div>
          <div class="closure-list">
            <div class="closure-step"><span class="closure-num">01</span><div><strong>锚定公开事实</strong><p>完整披露持仓、行业配置与策略，只取 as_of 前可得数据。</p></div></div>
            <div class="closure-step"><span class="closure-num">02</span><div><strong>度量拟合偏差</strong><p>共同交易日内计算日收益 MSE、总收益差与风险指标。</p></div></div>
            <div class="closure-step"><span class="closure-num">03</span><div><strong>多角色独立复核</strong><p>候选构造、讨论投票、风控审查均由确定性参数约束。</p></div></div>
            <div class="closure-step"><span class="closure-num">04</span><div><strong>冻结并持续监测</strong><p>冻结后采用买入持有口径，按交易日追踪残差与预警。</p></div></div>
          </div>
        </div>
        <div class="card card-pad-sm">
          <div class="callout callout-info">${icon("info", 17)}<div><strong>研究边界：</strong>偏离只说明影子组合与基金历史走势不一致，不能单独证明基金经理已经调仓；所有输出不构成投资建议。</div></div>
        </div>
      </div>
    </div>
  </div>`);
}

/* ------------------------------------------------------------------ research */
const ADVICE_EXAMPLES = [
  {
    tag: "行业 + 低波动",
    text: "我想用 50 万元投资银行和消费行业，偏好低波动、均衡分散，最多持有 10 只，单票不超过 15%，不模仿基金。",
  },
  {
    tag: "主题 + 收益目标",
    text: "我想用 100 万元投资高技术型企业，聚焦 AI 方向及产业链，希望波动率不超过 30%，目标年化收益约 15%，最多 8 只。",
  },
  {
    tag: "模仿公募基金",
    text: "参考基金 000039，用 50 万元构建低波动组合，最多 6 只，单票不超过 20%，截至 2026-12-20。",
  },
];

function shellDouble(value) {
  return `"${String(value ?? "").replace(/([\\"$`])/g, "\\$1")}"`;
}

function formNumber(value, fallback = 0) {
  const number = Number(value);
  return Number.isFinite(number) ? number : fallback;
}

function isValidDateInput(value) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(String(value || ""))) return false;
  return !Number.isNaN(new Date(`${value}T00:00:00Z`).getTime());
}

function trimNumber(value) {
  return Number(Number(value).toFixed(4));
}

function researchWindowHtml(asOf) {
  if (!isValidDateInput(asOf)) {
    return ["拟合窗", "验证窗", "监测起始"].map((label) => `<div class="window-item"><span>${label}</span><strong>—</strong></div>`).join("");
  }
  const window = autoWindow(asOf);
  return `<div class="window-item"><span>拟合窗</span><strong>${window.fit_start} ~ ${window.fit_end}</strong></div>
    <div class="window-item"><span>验证窗</span><strong>${window.validation_start} ~ ${window.validation_end}</strong></div>
    <div class="window-item"><span>监测起始</span><strong>${window.monitor_start}</strong></div>
    <div class="window-item"><span>回看窗口</span><strong>由 as_of 向前取交易日</strong></div>`;
}

function readResearchDom() {
  const lookback = $("#rsLookback")?.value ?? state.researchForm.lookback;
  const maxWeight = $("#rsMaxWeight")?.value ?? state.researchForm.max_weight_pct;
  const capital = $("#rsCapital")?.value ?? state.researchForm.capital_wan;
  const form = {
    fund_code: ($("#rsFundCode")?.value || "").trim(),
    fund_name: ($("#rsFundName")?.value || "").trim(),
    as_of: $("#rsAsOf")?.value || "",
    lookback: Math.round(formNumber(lookback, 90)),
    max_weight_pct: formNumber(maxWeight, 20),
    capital_wan: formNumber(capital, 100),
  };
  state.researchForm = form;
  return form;
}

function researchCliCommand(form) {
  const isDemo = profileMeta().engine === "demo";
  const parts = isDemo
    ? [
        "fund-shadow",
        "smoke",
        "--fund-code",
        form.fund_code || "000001",
        "--as-of",
        form.as_of || todayISO(),
      ]
    : [
        "fund-shadow",
        "research",
        "--fund-code",
        form.fund_code || "000001",
        ...(form.fund_name ? ["--fund-name", shellDouble(form.fund_name)] : []),
        "--as-of",
        form.as_of || todayISO(),
      ];
  parts.push(
    "--lookback-trading-days",
    String(form.lookback || 90),
    "--max-stock-weight",
    String(trimNumber((form.max_weight_pct ?? 20) / 100)),
    "--initial-capital",
    String(Math.round((form.capital_wan ?? 100) * 10000)),
  );
  if (isDemo) parts.push("--data-dir", '"var/smoke"');
  return parts.join(" ");
}

function refreshResearchDerived() {
  const form = readResearchDom();
  const windowHost = $("#researchWindow");
  if (windowHost) windowHost.innerHTML = researchWindowHtml(form.as_of);
  const cli = $("#researchCli");
  if (cli) cli.textContent = researchCliCommand(form);
  const lookbackValue = $("#rsLookbackValue");
  if (lookbackValue) lookbackValue.textContent = `${form.lookback} 日`;
}

function validateResearchForm(form) {
  if (!/^\d{6}$/.test(form.fund_code)) {
    toast("基金代码必须是 6 位数字", "error");
    $("#rsFundCode")?.focus();
    return false;
  }
  if (!isValidDateInput(form.as_of)) {
    toast("请选择有效的研究基准日", "error");
    $("#rsAsOf")?.focus();
    return false;
  }
  if (!(form.capital_wan > 0)) {
    toast("期初资金必须大于 0", "error");
    $("#rsCapital")?.focus();
    return false;
  }
  return true;
}

function researchJobPayload(form, type) {
  return {
    profile: state.profile,
    type,
    fund_code: form.fund_code,
    fund_name: form.fund_name || undefined,
    as_of: form.as_of,
    lookback_trading_days: form.lookback,
    max_stock_weight: trimNumber(form.max_weight_pct / 100),
    initial_capital: Math.round(form.capital_wan * 10000),
  };
}

async function submitResearchStart(mode) {
  const form = readResearchDom();
  if (!validateResearchForm(form)) return;
  const payload = researchJobPayload(form, mode === "demo" ? "demo_smoke" : "research");
  if (mode === "real") {
    const confirmed = await confirmAction({
      title: "开始真实影子研究？",
      message: `目标基金 ${form.fund_code}，基准日 ${form.as_of}，回看 ${form.lookback} 个交易日。\n\n任务会调用已配置的真实 LLM 与 AKShare，可能需要数分钟并消耗模型额度。研究不会操作真实账户。`,
      confirmLabel: "开始研究",
    });
    if (!confirmed) return;
  } else if (!state.health?.profiles?.demo) {
    toast("离线演示库不可用", "error");
    return;
  }
  await launchJob(payload);
}

async function submitResearchSync() {
  if (state.profile === "demo" || profileMeta().engine === "demo") {
    toast("数据预取仅支持研究库", "warning");
    return;
  }
  const form = readResearchDom();
  if (!validateResearchForm(form)) return;
  const confirmed = await confirmAction({
    title: "仅预取并缓存数据？",
    message: `将拉取基金 ${form.fund_code} 截至 ${form.as_of} 的完整披露持仓、行情与净值，并写入本地缓存。\n\n此任务不调用 LLM，不写入研究库，也不冻结版本；后续基金影子研究（research）会复用缓存。`,
    confirmLabel: "开始预取",
  });
  if (!confirmed) return;
  await launchJob(researchJobPayload(form, "sync"));
}

async function pageResearch(route, token) {
  const isDemo = profileMeta().engine === "demo";
  const llmReady = Boolean(state.health?.llm?.configured);
  const form = state.researchForm;
  const startDisabled = isDemo ? false : !llmReady;
  const startAction = isDemo ? "start-demo-research" : "start-real-research";
  const startLabel = isDemo ? "运行离线演示" : "开始真实研究";
  const startIcon = isDemo ? "play" : "research";
  const statusCallout = isDemo
    ? callout(
        "info",
        "<strong>离线演示库：</strong>使用明确标注的确定性教学 fixture、MockLLM 与真实 Python 沙盒，不访问网络、不写入研究库。演示结果不代表真实行情。",
        "info",
      )
    : llmReady
      ? callout(
          "success",
          `<strong>真实引擎已就绪：</strong>${esc(state.health?.llm?.model || "已配置模型")}。研究将访问配置的数据源并写入研究库。`,
          "check",
        )
      : callout(
          "warning",
          `<strong>真实引擎尚未配置。</strong>缺少：${(state.health?.llm?.missing || [])
            .map((key) => `<code>${esc(key)}</code>`)
            .join("、")}。可先查看配置方法，或切换到离线演示库体验流程。`,
          "alertTriangle",
        );
  const actions = `
    <button class="btn btn-primary btn-lg" type="button" data-action="${startAction}" data-busy-button="true" data-base-disabled="${
      startDisabled ? "true" : "false"
    }" ${startDisabled || hasActiveJob() ? "disabled" : ""}>
      ${icon(startIcon, 16)}${esc(startLabel)}
    </button>
    ${
      !isDemo && !llmReady
        ? `<button class="btn btn-outline" type="button" data-open-config>${icon("sliders", 16)}如何配置？</button>`
        : ""
    }
    <button class="btn btn-outline" type="button" data-profile-jump="${isDemo ? "main" : "demo"}">
      ${icon(isDemo ? "database" : "cpu", 16)}${isDemo ? "切换到研究库" : "打开离线演示库"}
    </button>`;
  setView(`<div class="page">
    ${pageHeader(
      "FUND SHADOW",
      "基金影子研究",
      "以最近一期完整披露持仓为锚，用回看窗口内的日收益 MSE 与总收益差判断是否需要进一步模拟；所有指标在运行时沙盒中重算。",
      actions,
    )}
    <div class="workbench-layout">
      <div class="stack">
        <section class="card form-card">
          <div class="card-head">
            <div>
              <div class="eyebrow">NEW RESEARCH RUN</div>
              <h2 style="margin-top:8px">配置研究任务</h2>
              <p class="card-sub">只需确定基金、基准日与回看窗口；拟合 / 验证窗口与监测起始日按 CLI 相同规则自动推导。</p>
            </div>
            ${reprPillForProfile(isDemo)}
          </div>
          <div class="form-grid">
            <div class="field">
              <label class="field-label" for="rsFundCode">目标基金代码</label>
              <input class="input mono" id="rsFundCode" inputmode="numeric" maxlength="6" autocomplete="off" placeholder="例如 000039" value="${esc(form.fund_code)}" />
              <div class="field-hint">6 位公募基金代码；数据层会识别基金名称、份额类别与跟踪指数。</div>
            </div>
            <div class="field">
              <label class="field-label" for="rsAsOf">研究基准日 <span class="optional">as_of</span></label>
              <input class="input" id="rsAsOf" type="date" value="${esc(form.as_of)}" />
              <div class="field-hint">只使用该日期之前已经公开可得的数据，不会读取未来信息。</div>
            </div>
            <div class="field span-2">
              <label class="field-label" for="rsLookback">回看交易日数 <span class="range-value" id="rsLookbackValue">${esc(String(form.lookback))} 日</span></label>
              <div class="range-row">
                <input id="rsLookback" type="range" min="20" max="250" step="5" value="${esc(String(form.lookback))}" aria-label="回看交易日数" />
                <div class="range-value" style="border:0;background:transparent;padding:0;text-align:right">20 — 250</div>
              </div>
              <div class="field-hint">默认 90 个交易日。回看窗口、拟合窗口与验证窗口均以共同交易日对齐。</div>
            </div>
            <div class="field">
              <label class="field-label" for="rsMaxWeight">单票权重上限</label>
              <div class="input-affix">
                <input class="input" id="rsMaxWeight" type="number" min="0" max="100" step="0.5" value="${esc(String(form.max_weight_pct))}" />
                <span class="input-suffix">%</span>
              </div>
              <div class="field-hint">候选组合与优化器都会遵守该上限；默认 20%。</div>
            </div>
            <div class="field">
              <label class="field-label" for="rsCapital">期初资金</label>
              <div class="input-affix">
                <input class="input" id="rsCapital" type="number" min="0.01" step="1" value="${esc(String(form.capital_wan))}" />
                <span class="input-suffix">万元</span>
              </div>
              <div class="field-hint">用于虚拟账本与权重换算；不连接任何真实账户。</div>
            </div>
          </div>
          <div class="window-preview" id="researchWindow">${researchWindowHtml(form.as_of)}</div>
          <details class="form-advanced">
            <summary>可选设置</summary>
            <div class="form-grid">
              <div class="field span-2">
                <label class="field-label" for="rsFundName">基金名称 <span class="optional">可选</span></label>
                <input class="input" id="rsFundName" autocomplete="off" placeholder="留空时由数据研究员按代码解析" value="${esc(form.fund_name)}" />
              </div>
            </div>
          </details>
          ${isDemo ? "" : `<div class="form-status">${statusCallout}</div>`}
          <div class="cli-box">
            <div class="cli-box-head">
              <span>等效 CLI 命令</span>
              <button class="cli-copy" type="button" data-copy-target="#researchCli">${icon("copy", 12)} 复制</button>
            </div>
            <pre class="cli-command" id="researchCli">${esc(researchCliCommand(form))}</pre>
          </div>
          <div class="form-actions">
            <button class="btn btn-primary btn-lg" type="button" data-action="${startAction}" data-busy-button="true" data-base-disabled="${
              startDisabled ? "true" : "false"
            }" ${startDisabled || hasActiveJob() ? "disabled" : ""}>
              ${icon("play", 16)}${esc(startLabel)}
            </button>
            ${
              isDemo
                ? ""
                : `<button class="btn btn-outline" type="button" data-action="sync-research" data-busy-button="true" data-base-disabled="false" ${
                    hasActiveJob() ? "disabled" : ""
                  } title="只拉取并缓存行情、净值与持仓数据，不调用 LLM，不写入研究库">${icon("database", 16)}仅预取数据</button>`
            }
            <span class="small muted">${
              isDemo
                ? "离线演示会同时执行一次下一交易日监测。"
                : "真实研究不会调整真实账户，结果仅用于研究。可先预取再研究，后续研究会复用本地缓存。"
            }</span>
          </div>
        </section>
        ${
          isDemo
            ? `<div class="form-status">${statusCallout}</div>`
            : ""
        }
      </div>
      <div class="stack">
        <section class="card card-pad">
          <div class="eyebrow">RESEARCH PIPELINE</div>
          <div class="section-title" style="margin-top:8px">一次研究如何走完</div>
          <div class="process-list">
            <div class="process-step"><span class="process-node">1</span><div><strong>研究总监 intake</strong><p>校验基金代码、基准日与约束；确定任务范围。</p></div></div>
            <div class="process-step"><span class="process-node">2</span><div><strong>数据研究员快照</strong><p>读取完整披露持仓、行业配置、策略、跟踪指数与基准行情。</p></div></div>
            <div class="process-step"><span class="process-node">3</span><div><strong>研究员 1 锚定检查</strong><p>若 MSE 与总收益差同时低于阈值，跳过 2/3 与风控，直接冻结。</p></div></div>
            <div class="process-step"><span class="process-node">4</span><div><strong>研究员 2 / 3 模拟</strong><p>权重优化候选与行业贴合候选分别构造，禁止编造指标。</p></div></div>
            <div class="process-step"><span class="process-node">5</span><div><strong>讨论、风控与冻结</strong><p>排序投票后经风控审查，由运行时选优并冻结虚拟账本。</p></div></div>
            <div class="process-step"><span class="process-node">6</span><div><strong>报告编辑与可视化</strong><p>生成 Markdown，并在需要时附加 SVG / CSV 图表。</p></div></div>
          </div>
        </section>
        <section class="card card-pad">
          <div class="eyebrow">GUARDRAILS</div>
          <div class="section-title" style="margin-top:8px">硬约束与默认阈值</div>
          <div class="threshold-list">
            <div class="threshold-row"><span>无重大调仓 · 日收益 MSE</span><strong>≤ ${esc(String(state.health?.defaults?.anchor_daily_mse_threshold ?? "0.00002"))}</strong></div>
            <div class="threshold-row"><span>无重大调仓 · 总收益差</span><strong>≤ ${fmtPct(state.health?.defaults?.anchor_total_return_gap_threshold ?? 0.02, 1)}</strong></div>
            <div class="threshold-row"><span>模拟参考 MSE</span><strong>≤ ${esc(String(state.health?.defaults?.simulation_daily_mse_threshold ?? "0.00008"))}</strong></div>
            <div class="threshold-row"><span>模拟单票上限</span><strong>≤ ${fmtPct(state.health?.defaults?.simulation_max_stock_weight ?? 0.2, 0)}</strong></div>
            <div class="threshold-row"><span>默认回看窗口</span><strong>90 个交易日</strong></div>
          </div>
          <div style="margin-top:16px">${callout(
            "info",
            "阈值可由环境变量或数据研究员在安全范围内确认。MSE 低只代表历史走势接近，不能证明基金经理已经调仓，也不代表未来表现。",
            "shield",
          )}</div>
        </section>
      </div>
    </div>
  </div>`);
  bindResearchPage();
}

function reprPillForProfile(isDemo) {
  return isDemo
    ? `<span class="pill pill-amber"><i class="pill-dot"></i>离线演示库</span>`
    : `<span class="pill pill-green"><i class="pill-dot"></i>研究库</span>`;
}

function bindResearchPage() {
  const root = $("#view .page");
  if (!root) return;
  root.addEventListener("input", (event) => {
    const target = event.target;
    if (target instanceof HTMLInputElement) {
      if (target.id === "rsLookback") {
        const label = $("#rsLookbackValue");
        if (label) label.textContent = `${target.value} 日`;
      }
      refreshResearchDerived();
    }
  });
  root.addEventListener("click", async (event) => {
    const target = event.target instanceof Element ? event.target : null;
    if (!target) return;
    const actionButton = target.closest("[data-action]");
    if (!actionButton) return;
    if (actionButton.dataset.action === "start-demo-research") {
      await submitResearchStart("demo");
    } else if (actionButton.dataset.action === "start-real-research") {
      await submitResearchStart("real");
    } else if (actionButton.dataset.action === "sync-research") {
      await submitResearchSync();
    }
  });
}

/* ------------------------------------------------------------------ advice */
const ADVICE_FIELDS = [
  ["advReference", "reference"],
  ["advCapital", "capital_wan"],
  ["advUniverse", "universe"],
  ["advVolatility", "volatility"],
  ["advStrategy", "strategy"],
  ["advScope", "scope"],
  ["advNotes", "notes"],
  ["advAsOf", "as_of"],
  ["advLookback", "lookback"],
  ["advMaxWeight", "max_weight_pct"],
];

function readAdviceDom() {
  const current = state.adviceForm;
  const form = {
    text: $("#advText")?.value ?? current.text,
    reference: ($("#advReference")?.value ?? current.reference).trim(),
    capital_wan: ($("#advCapital")?.value ?? current.capital_wan ?? "").trim(),
    universe: ($("#advUniverse")?.value ?? current.universe).trim(),
    volatility: ($("#advVolatility")?.value ?? current.volatility).trim(),
    strategy: ($("#advStrategy")?.value ?? current.strategy).trim(),
    scope: ($("#advScope")?.value ?? current.scope).trim(),
    notes: ($("#advNotes")?.value ?? current.notes).trim(),
    as_of: $("#advAsOf")?.value ?? current.as_of,
    lookback: Math.round(formNumber($("#advLookback")?.value ?? current.lookback, 90)),
    max_weight_pct: formNumber($("#advMaxWeight")?.value ?? current.max_weight_pct, 20),
  };
  state.adviceForm = form;
  return form;
}

function adviceCliCommand(form) {
  const parts = ["fund-shadow", "advise"];
  if (form.text) parts.push("--request", shellDouble(form.text));
  if (form.reference) parts.push("--reference-fund-code", form.reference);
  if (form.universe) parts.push("--universe", shellDouble(form.universe));
  if (form.capital_wan !== "" && Number(form.capital_wan) > 0) {
    parts.push("--available-capital", String(Math.round(Number(form.capital_wan) * 10000)));
  }
  if (form.volatility) parts.push("--volatility-tolerance", shellDouble(form.volatility));
  if (form.strategy) parts.push("--strategy-template", shellDouble(form.strategy));
  if (form.scope) parts.push("--investment-scope", shellDouble(form.scope));
  if (form.notes) parts.push("--investment-notes", shellDouble(form.notes));
  parts.push(
    "--as-of",
    form.as_of || todayISO(),
    "--lookback-trading-days",
    String(form.lookback || 90),
    "--max-stock-weight",
    String(trimNumber(form.max_weight_pct / 100)),
  );
  return parts.join(" ");
}

function refreshAdviceDerived() {
  const form = readAdviceDom();
  const count = $("#advCount");
  if (count) count.textContent = `${form.text.length} / 4000`;
  const cli = $("#advCli");
  if (cli) cli.textContent = adviceCliCommand(form);
  const preview = $("#advPreview");
  if (preview) {
    preview.textContent = form.text.trim()
      ? form.text.trim()
      : "尚未填写投资意向。可以点击右侧示例，或用自然语言描述投资范围、方法、资金与约束。";
    preview.classList.toggle("muted", !form.text.trim());
  }
}

async function submitAdvice() {
  if (profileMeta().engine !== "real") {
    toast("自主策略建议仅支持研究库与真实引擎", "warning");
    return;
  }
  if (!state.health?.llm?.configured) {
    toast("请先完成 LLM 配置", "warning");
    openConfigDrawer();
    return;
  }
  const form = readAdviceDom();
  if (!form.text && !form.reference && !form.universe) {
    toast("请至少填写投资意向、参考基金代码或股票池中的一项", "error");
    $("#advText")?.focus();
    return;
  }
  if (form.reference && !/^\d{6}$/.test(form.reference)) {
    toast("参考基金代码必须是 6 位数字", "error");
    $("#advReference")?.focus();
    return;
  }
  if (form.capital_wan !== "" && !(Number(form.capital_wan) > 0)) {
    toast("可用资金必须大于 0，或留空", "error");
    $("#advCapital")?.focus();
    return;
  }
  if (!isValidDateInput(form.as_of)) {
    toast("请选择有效的研究基准日", "error");
    $("#advAsOf")?.focus();
    return;
  }
  const payload = {
    profile: "main",
    type: "advise",
    request_text: form.text || undefined,
    reference_fund_code: form.reference || undefined,
    universe: form.universe || undefined,
    available_capital:
      form.capital_wan !== "" && Number(form.capital_wan) > 0
        ? Math.round(Number(form.capital_wan) * 10000)
        : undefined,
    volatility_tolerance: form.volatility || undefined,
    strategy_template: form.strategy || undefined,
    investment_scope: form.scope || undefined,
    investment_notes: form.notes || undefined,
    as_of: form.as_of,
    lookback_trading_days: form.lookback,
    max_stock_weight: trimNumber(form.max_weight_pct / 100),
  };
  const confirmed = await confirmAction({
    title: "开始自主策略研究？",
    message: `研究总监会先解析投资意向，再由量化研究研究员或研究员 2/3 构建候选组合。\n\n任务将调用真实 LLM 与 AKShare，可能耗时数分钟并消耗模型额度。结果仅为研究性模拟，不构成投资建议。`,
    confirmLabel: "生成建议",
  });
  if (!confirmed) return;
  await launchJob(payload);
}

async function pageAdvice(route, token) {
  const profile = profileMeta();
  const isDemo = profile.engine === "demo";
  const llmReady = Boolean(state.health?.llm?.configured);
  const allowed = !isDemo && llmReady;
  const form = state.adviceForm;
  const primaryDisabled = !allowed;
  const topNotice = isDemo
    ? callout(
        "warning",
        "<strong>自主策略建议不会在离线演示库中执行。</strong>该分支需要研究总监与量化/组合研究员的真实或模拟 LLM 协作，当前 Web 仅对研究库且已配置 LLM 时开放。你可以在这里编写需求、查看示例并复制 CLI 命令，或先切换到基金影子演示。",
        "alertTriangle",
      )
    : !llmReady
      ? callout(
          "warning",
          `<strong>真实引擎尚未配置。</strong>缺少：${(state.health?.llm?.missing || [])
            .map((key) => `<code>${esc(key)}</code>`)
            .join("、")}。完成配置后重启 Web 服务即可提交。`,
          "alertTriangle",
        )
      : callout(
          "success",
          `<strong>真实引擎已就绪：</strong>${esc(state.health?.llm?.model || "已配置模型")}。自然语言需求将由研究总监在 intake 阶段解析并合并约束。`,
          "check",
        );
  setView(`<div class="page">
    ${pageHeader(
      "AUTONOMOUS STRATEGY",
      "自主策略建议",
      "用一次自然语言说清投资意向。研究总监解析核心意图与约束，再根据是否模仿基金选择量化因子路径或研究员 2/3 路径。",
      `<a class="btn btn-outline" href="#/research">${icon("research", 16)}基金影子研究</a>`,
    )}
    ${topNotice}
    <div class="workbench-layout" style="margin-top:18px">
      <div class="stack">
        <section class="card form-card">
          <div class="card-head">
            <div>
              <div class="eyebrow">ONE-SHOT INTENT</div>
              <h2 style="margin-top:8px">描述你的投资意向</h2>
              <p class="card-sub">不需要逐项填写。系统会拆解范围、方法、资金、波动与约束；解析出的歧义和假设会记录在运行详情中。</p>
            </div>
            <span class="pill pill-${isDemo ? "amber" : "green"}"><i class="pill-dot"></i>${
              isDemo ? "仅编辑" : allowed ? "可提交" : "待配置"
            }</span>
          </div>
          <div class="field">
            <label class="field-label" for="advText">投资意向 <span class="optional">≤ 4000 字</span></label>
            <textarea class="textarea" id="advText" maxlength="4000" placeholder="例如：我想用 50 万元投资银行和消费行业，偏好低波动、均衡分散，最多持有 10 只，单票不超过 15%，不模仿基金。">${esc(
              form.text,
            )}</textarea>
            <div class="input-meta">
              <span>建议一次写清：范围、选股方式、资金、波动、数量、是否参考基金、其他约束。</span>
              <span id="advCount">${esc(String(form.text.length))} / 4000</span>
            </div>
          </div>
          <div class="form-grid" style="margin-top:17px">
            <div class="field">
              <label class="field-label" for="advReference">参考基金代码 <span class="optional">可选</span></label>
              <input class="input mono" id="advReference" inputmode="numeric" maxlength="6" autocomplete="off" placeholder="留空为自主选股" value="${esc(form.reference)}" />
              <div class="field-hint">在文本中写“参考基金 000039”也可被研究总监解析；这里填写更明确。</div>
            </div>
            <div class="field">
              <label class="field-label" for="advCapital">可用资金 <span class="optional">可选</span></label>
              <div class="input-affix">
                <input class="input" id="advCapital" type="number" min="0.01" step="1" placeholder="留空按默认档位" value="${esc(String(form.capital_wan))}" />
                <span class="input-suffix">万元</span>
              </div>
              <div class="field-hint">未填资金时默认最多 8 只；填资金后按档位推导默认持有数量。</div>
            </div>
            <div class="field span-2">
              <label class="field-label" for="advUniverse">股票池 <span class="optional">可选，逗号分隔 6 位代码</span></label>
              <input class="input mono" id="advUniverse" autocomplete="off" placeholder="例如 600036,601398,000858" value="${esc(form.universe)}" />
              <div class="field-hint">不填时：无参考基金使用默认研究股票池，有参考基金沿用其完整持仓 / 行业股票池。</div>
            </div>
            <div class="field span-2">
              <label class="field-label" for="advVolatility">可接受波动说明 <span class="optional">可选</span></label>
              <input class="input" id="advVolatility" autocomplete="off" placeholder="例如：低波动 / 年化波动不超过 15%" value="${esc(form.volatility)}" />
            </div>
          </div>
          <details class="form-advanced">
            <summary>更多结构化补充与窗口设置</summary>
            <div class="form-grid">
              <div class="field">
                <label class="field-label" for="advStrategy">选股方式 / 策略说明</label>
                <input class="input" id="advStrategy" placeholder="低波动、均衡分散、动量、价值……" value="${esc(form.strategy)}" />
              </div>
              <div class="field">
                <label class="field-label" for="advScope">选股范围补充</label>
                <input class="input" id="advScope" placeholder="行业、主题或风格说明" value="${esc(form.scope)}" />
              </div>
              <div class="field span-2">
                <label class="field-label" for="advNotes">其他投资要求</label>
                <input class="input" id="advNotes" placeholder="例如：排除 ST、单票不超过 15%、目标年化收益等" value="${esc(form.notes)}" />
              </div>
              <div class="field">
                <label class="field-label" for="advAsOf">研究基准日</label>
                <input class="input" id="advAsOf" type="date" value="${esc(form.as_of)}" />
              </div>
              <div class="field">
                <label class="field-label" for="advLookback">回看交易日数</label>
                <input class="input" id="advLookback" type="number" min="20" max="250" step="5" value="${esc(String(form.lookback))}" />
              </div>
              <div class="field">
                <label class="field-label" for="advMaxWeight">单票权重上限</label>
                <div class="input-affix">
                  <input class="input" id="advMaxWeight" type="number" min="0" max="100" step="0.5" value="${esc(String(form.max_weight_pct))}" />
                  <span class="input-suffix">%</span>
                </div>
              </div>
            </div>
          </details>
          <div style="margin-top:18px">
            <div class="eyebrow">PARSED-INTENT PREVIEW</div>
            <div class="intent-quote muted" id="advPreview" style="margin-top:10px">尚未填写投资意向。可以点击右侧示例，或用自然语言描述投资范围、方法、资金与约束。</div>
          </div>
          <div class="cli-box">
            <div class="cli-box-head">
              <span>等效 CLI 命令</span>
              <button class="cli-copy" type="button" data-copy-target="#advCli">${icon("copy", 12)} 复制</button>
            </div>
            <pre class="cli-command" id="advCli">${esc(adviceCliCommand(form))}</pre>
          </div>
          <div class="form-actions">
            <button class="btn btn-primary btn-lg" type="button" data-action="start-advice" data-busy-button="true" data-base-disabled="${
              primaryDisabled ? "true" : "false"
            }" ${primaryDisabled || hasActiveJob() ? "disabled" : ""}>
              ${icon("advice", 16)}生成策略建议
            </button>
            <button class="btn btn-quiet" type="button" data-action="clear-advice">${icon("refresh", 15)}清空</button>
            ${
              !isDemo && !llmReady
                ? `<button class="btn btn-outline" type="button" data-open-config>${icon("sliders", 15)}配置方法</button>`
                : ""
            }
            ${
              isDemo
                ? `<button class="btn btn-outline" type="button" data-profile-jump="main">${icon("database", 15)}切换到研究库</button>`
                : ""
            }
          </div>
        </section>
      </div>
      <div class="stack">
        <section class="card card-pad-sm">
          <div class="callout callout-info">${icon("info", 17)}<div><strong>为什么只需要一段话？</strong> 研究总监会在 intake 阶段把原文解析为摘要、条件、约束、歧义与假设；缺失字段才由运行时按规则补充，不会悄悄忽略你的限制。</div></div>
        </section>
        <section class="card card-pad">
          <div class="eyebrow">EXAMPLES</div>
          <div class="section-title" style="margin-top:8px">从一个例子开始</div>
          <p class="card-sub">点击即可填入左侧输入框，再按需修改。</p>
          <div class="advice-examples" style="margin-top:14px">
            ${ADVICE_EXAMPLES.map(
              (example, index) => `<button class="example-prompt" type="button" data-example-index="${index}">
                <span>${esc(example.tag)}</span>${esc(example.text)}
              </button>`,
            ).join("")}
          </div>
        </section>
        <section class="card card-pad">
          <div class="eyebrow">INPUT CHECKLIST</div>
          <div class="section-title" style="margin-top:8px">建议覆盖的方向</div>
          <div class="note-list">
            <div class="note-row">投资范围：股票代码，或行业 / 主题偏好</div>
            <div class="note-row">选股方式：均衡分散、低波动、动量、价值、质量等</div>
            <div class="note-row">可用资金：例如 50 万元；未提供时默认最多 8 只</div>
            <div class="note-row">波动容忍：例如低波动、年化波动不超过 15%</div>
            <div class="note-row">持有数量与单票上限：例如最多 10 只、单票不超过 15%</div>
            <div class="note-row">是否模仿公募基金：如需要请写 6 位基金代码</div>
            <div class="note-row">其他约束：排除 ST、截至某个研究基准日等</div>
          </div>
        </section>
        <section class="card card-pad">
          <div class="eyebrow">TWO ROUTES</div>
          <div class="section-title" style="margin-top:8px">系统如何选择研究路径</div>
          <div class="route-cards">
            <div class="route-card">
              <span class="route-tag">${icon("cpu", 14)} 无参考基金</span>
              <p>量化研究研究员 → stock-selection 条件 → factor.mining 因子检验 → 风险审查 → 冻结 → 策略建议报告。</p>
            </div>
            <div class="route-card">
              <span class="route-tag">${icon("layers", 14)} 有参考基金</span>
              <p>研究员 2 相对参考基金拟合 + 研究员 3 行业 / 策略构造 → 讨论投票 → 风险审查 → 冻结 → 对比报告。</p>
            </div>
          </div>
          <div style="margin-top:14px">${callout(
            "info",
            "目标年化收益、波动上限等期望会被记录并对照披露，但不会被伪装成承诺；无法执行的筛选条件会显式标注数据限制。",
            "shield",
          )}</div>
        </section>
      </div>
    </div>
  </div>`);
  refreshAdviceDerived();
  bindAdvicePage();
}

function bindAdvicePage() {
  const root = $("#view .page");
  if (!root) return;
  const textarea = $("#advText");
  textarea?.addEventListener("input", refreshAdviceDerived);
  root.addEventListener("input", (event) => {
    const target = event.target;
    if (!(target instanceof HTMLElement)) return;
    if (target.id === "advText") return;
    refreshAdviceDerived();
  });
  root.addEventListener("click", async (event) => {
    const target = event.target instanceof Element ? event.target : null;
    if (!target) return;
    const example = target.closest("[data-example-index]");
    if (example) {
      const chosen = ADVICE_EXAMPLES[Number(example.dataset.exampleIndex)];
      if (chosen && textarea) {
        textarea.value = chosen.text;
        readAdviceDom();
        refreshAdviceDerived();
        textarea.focus();
        textarea.setSelectionRange(textarea.value.length, textarea.value.length);
      }
      return;
    }
    const action = target.closest("[data-action]");
    if (!action) return;
    if (action.dataset.action === "start-advice") {
      await submitAdvice();
    } else if (action.dataset.action === "clear-advice") {
      state.adviceForm = {
        text: "",
        reference: "",
        universe: "",
        capital_wan: "",
        volatility: "",
        strategy: "",
        scope: "",
        notes: "",
        as_of: todayISO(),
        lookback: 90,
        max_weight_pct: 20,
      };
      if (textarea) textarea.value = "";
      ADVICE_FIELDS.forEach(([domId, key]) => {
        const element = document.getElementById(domId);
        if (element) element.value = state.adviceForm[key] ?? "";
      });
      refreshAdviceDerived();
      toast("已清空输入", "info");
    }
  });
}

/* ------------------------------------------------------------------ versions */
async function pageVersions(route, token) {
  const data = await api.versions(state.profile);
  if (token !== state.renderToken) return;
  const versions = data.versions || [];
  const actions = `<a class="btn btn-primary" href="#/research">${icon("plus", 16)}新建影子研究</a>
    <a class="btn btn-outline" href="#/monitor">${icon("monitor", 16)}日频监测</a>`;
  let listHtml;
  if (versions.length) {
    listHtml = versions
      .map((version) => {
        const metrics = version.metrics || {};
        const search = [version.id, version.title, version.candidate_id, version.as_of, version.run_id]
          .join(" ")
          .toLowerCase();
        return `<a class="card version-row" href="${versionHref(version.id)}" data-version-search="${esc(
          search,
        )}">
          <div class="version-row-title">
            <h3>${esc(version.title)}</h3>
            <div class="row-sub">
              <span class="detail-id">${esc(version.id)}</span>
              <span class="chip">${esc(version.candidate_id)}</span>
              <span class="chip">截至 ${esc(fmtDate(version.as_of))}</span>
              <span class="chip">${version.stock_count} 只股票 · 现金 ${fmtPct(version.cash_weight, 1)}</span>
              ${pill(version.status)}
            </div>
          </div>
          <div class="version-row-metric"><span>日收益 MSE</span><strong>${esc(fmtMse(metrics.daily_mse))}</strong></div>
          <div class="version-row-metric"><span>总收益差</span><strong>${esc(fmtPct(metrics.total_return_gap, 2, true))}</strong></div>
          <div class="version-row-metric"><span>年化波动</span><strong>${esc(fmtPct(metrics.annualized_volatility, 1))}</strong></div>
          <span class="version-row-arrow">${icon("arrowRight", 17)}</span>
        </a>`;
      })
      .join("");
  } else {
    listHtml = `<div class="card card-pad">${emptyState({
      iconName: "versions",
      title: "还没有冻结版本",
      text:
        state.profile === "demo"
          ? "离线演示库还是空的。运行一次离线演示即可生成确定性组合、报告与下一交易日监测。"
          : "完成一次基金影子研究或自主策略建议后，冻结版本会出现在这里。",
      action: `<a class="btn btn-primary" href="#/research">${icon("play", 15)}去运行一次研究</a>`,
    })}</div>`;
  }
  setView(`<div class="page">
    ${pageHeader(
      "FROZEN PORTFOLIOS",
      "冻结版本",
      "每个版本都是一次研究产出的买入持有组合：权重在冻结时确定，后续监测不会再调整。点击任一版本查看持仓、指标与关联证据。",
      actions,
    )}
    <div class="toolbar">
      <div class="search-box">
        ${icon("search", 17)}
        <input class="input" id="versionSearch" type="search" placeholder="搜索版本、基金、候选或日期" aria-label="搜索冻结版本" />
      </div>
      <span class="chip"><strong>${versions.length}</strong> 个版本</span>
      <span class="toolbar-spacer"></span>
      ${profileMeta().engine === "demo" ? '<span class="pill pill-amber"><i class="pill-dot"></i>离线演示库</span>' : ""}
    </div>
    <div class="version-list" id="versionList">${listHtml}</div>
    <div class="card card-pad" id="versionSearchEmpty" hidden style="margin-top:12px">
      ${emptyState({ iconName: "search", title: "没有匹配的版本", text: "换一个关键词试试。" })}
    </div>
  </div>`);
  const input = $("#versionSearch", view());
  if (input) {
    input.addEventListener("input", () => {
      const keyword = input.value.trim().toLowerCase();
      const rows = $$("[data-version-search]", view());
      let visible = 0;
      rows.forEach((row) => {
        const match = !keyword || row.dataset.versionSearch.includes(keyword);
        row.hidden = !match;
        if (match) visible += 1;
      });
      const empty = $("#versionSearchEmpty");
      if (empty) empty.hidden = visible > 0 || rows.length === 0;
    });
  }
}

async function pageVersionDetail(route, token) {
  const detail = await api.version(state.profile, route.param);
  if (token !== state.renderToken) return;
  const version = detail;
  const metrics = version.metrics || {};
  const defaults = state.health?.defaults || {};
  const holdings = version.holdings || [];
  const proxies = version.proxies || [];
  const cash = Number(version.cash_weight || 0);
  const top = holdings.slice(0, 6);
  const coveredTop = top.reduce((sum, holding) => sum + Number(holding.weight || 0), 0);
  const proxyTotal = proxies.reduce((sum, holding) => sum + Number(holding.weight || 0), 0);
  const rest = Math.max(0, 1 - cash - coveredTop - proxyTotal);
  const segments = top.map((holding, index) => ({
    label: `${holding.symbol} ${holding.name || ""}`.trim(),
    weight: holding.weight,
    tone: index + 1,
  }));
  if (rest > 0.0005) segments.push({ label: "其余股票", weight: rest, tone: "other" });
  if (proxyTotal > 0.0005) segments.push({ label: "代理资产", weight: proxyTotal, tone: 7 });
  segments.push({ label: "现金", weight: cash, tone: "cash" });
  const secondary = [];
  for (const [key, label, kind] of METRIC_DEFS) {
    if (metrics[key] !== null && metrics[key] !== undefined) {
      const signed = key.includes("return") || key === "total_return_gap";
      const rendered =
        kind === "pct"
          ? fmtPct(metrics[key], 2, signed)
          : kind === "int"
            ? String(metrics[key])
            : fmtNum(metrics[key], 4);
      secondary.push(`<div class="kv-item"><span>${esc(label)}</span><strong class="num">${esc(rendered)}</strong></div>`);
    }
  }
  const maxWeight = Math.max(...holdings.map((item) => Number(item.weight || 0)), 0.0001);
  const holdingRows = holdings
    .map((holding, index) => {
      const search = `${holding.symbol} ${holding.name || ""}`.toLowerCase();
      return `<tr data-holding-row data-search="${esc(search)}" ${index >= 25 ? "hidden" : ""}>
        <td>
          <div class="holding-name"><strong>${esc(holding.name || "—")}</strong><span class="code-tag">${esc(
            holding.symbol,
          )}</span></div>
        </td>
        <td class="right">
          <div class="weight-cell">
            <div class="weight-track"><div class="weight-fill" style="width:${(
              (Number(holding.weight || 0) / maxWeight) *
              100
            ).toFixed(2)}%"></div></div>
            <span class="weight-number">${fmtPct(holding.weight, 2)}</span>
          </div>
        </td>
      </tr>`;
    })
    .join("");
  const proxyRows = proxies.length
    ? `<div class="holdings-foot" style="border-top:1px dashed var(--line);padding-top:12px">
        <span>代理资产：${proxies
          .map((item) => `<span class="code-tag">${esc(item.symbol)}</span> ${fmtPct(item.weight, 2)}`)
          .join(" · ")}</span>
      </div>`
    : "";
  const reports = version.reports || [];
  const monitors = version.monitors || [];
  const run = version.run;
  const reportsHtml = reports.length
    ? reports
        .map(
          (report) =>
            `<a class="mini-report-row" href="${reportHref(report.id)}">${icon("reports", 15)}<span>${esc(
              report.title,
            )}</span></a>`,
        )
        .join("")
    : '<p class="small muted">这次运行还没有生成报告。</p>';
  const monitorsHtml = monitors.length
    ? `<div class="meta-list">${monitors
        .slice()
        .sort((a, b) => String(b.monitor_date).localeCompare(String(a.monitor_date)))
        .slice(0, 4)
        .map(
          (monitor) =>
            `<div class="meta-row"><dt>${esc(fmtDate(monitor.monitor_date))}</dt><dd>${pill(
              monitor.alert_level,
            )} <span class="num">${fmtPct(monitor.residual, 2, true)}</span></dd></div>`,
        )
        .join("")}</div>`
    : `<div style="margin-top:13px">${callout(
        "info",
        "截至当前数据库，这个版本还没有日频监测记录。监测起始日为 " +
          `<strong>${esc(fmtDate(version.monitor_start))}</strong>。`,
        "clock",
      )}</div>`;
  setView(`<div class="page">
    <a class="detail-back" href="#/versions">${icon("arrowLeft", 15)}返回冻结版本</a>
    <div class="detail-title-row">
      <div style="min-width:0">
        <div class="detail-id-row">
          ${pill(version.status)}
          <span class="detail-id">${esc(version.id)}</span>
          <button class="copy-inline" type="button" data-copy-text="${esc(version.id)}">${icon("copy", 12)}复制 ID</button>
        </div>
        <h1>${esc(version.title)}</h1>
        <div class="detail-id-row" style="margin-top:10px">
          <span class="chip">候选 <strong>${esc(version.candidate_id)}</strong></span>
          <span class="chip">截至 <strong>${esc(fmtDate(version.as_of))}</strong></span>
          <span class="chip">${version.stock_count} 只股票</span>
          <span class="chip">现金 <strong>${fmtPct(cash, 2)}</strong></span>
        </div>
      </div>
      <div class="page-actions">
        <a class="btn btn-primary" href="#/monitor?version=${encodeURIComponent(version.id)}">${icon("monitor", 16)}执行日频监测</a>
        <a class="btn btn-outline" href="${runHref(version.run_id)}">${icon("runs", 16)}查看原运行</a>
        ${reports[0] ? `<a class="btn btn-outline" href="${reportHref(reports[0].id)}">${icon("reports", 16)}阅读报告</a>` : ""}
        <button class="btn btn-outline" type="button" id="toggleVersionSideBtn" aria-expanded="${String(!state.versionSideCollapsed)}">${icon("panelRight", 15)}<span>${state.versionSideCollapsed ? "展开侧栏" : "收起侧栏"}</span></button>
        <button class="btn btn-danger-outline" type="button" data-action="delete-version" data-version-id="${esc(version.id)}" data-redirect="true">${icon("trash", 15)}删除版本</button>
      </div>
    </div>
    <div class="version-layout ${state.versionSideCollapsed ? "is-side-collapsed" : ""}" id="versionLayout">
      <div class="stack">
        <section class="card card-pad">
          <div class="section-head">
            <div class="section-title">${icon("target", 19)}关键指标</div>
            <span class="small muted">窗口 ${esc(String(metrics.lookback_days ?? "—"))} 个交易日</span>
          </div>
          <div class="metric-grid" style="margin-top:2px">
            <div class="metric-card">
              <div class="metric-label">日收益 MSE</div>
              <div class="metric-value">${esc(fmtMse(metrics.daily_mse))}</div>
              <div class="metric-sub">模拟参考阈值 ≤ ${esc(String(defaults.simulation_daily_mse_threshold ?? "0.00008"))}</div>
            </div>
            <div class="metric-card">
              <div class="metric-label">总收益差</div>
              <div class="metric-value">${esc(fmtPct(metrics.total_return_gap, 2, true))}</div>
              <div class="metric-sub">组合 ${fmtPct(metrics.shadow_total_return, 2)} / 基金 ${fmtPct(metrics.fund_total_return, 2)}</div>
            </div>
            <div class="metric-card">
              <div class="metric-label">年化波动</div>
              <div class="metric-value">${esc(fmtPct(metrics.annualized_volatility, 1))}</div>
              <div class="metric-sub">历史窗口统计</div>
            </div>
            <div class="metric-card">
              <div class="metric-label">最大回撤</div>
              <div class="metric-value">${esc(fmtPct(metrics.max_drawdown, 1))}</div>
              <div class="metric-sub">组合历史拟合</div>
            </div>
          </div>
          <div class="kv-grid">${secondary.join("")}</div>
          <div style="margin-top:16px">${callout(
            "info",
            "以上指标由运行时沙盒在共同交易日上确定性重算。MSE 低只表示与目标 / 参考基金历史走势一致，不代表未来有效，也不能单独证明基金经理调仓。",
            "info",
          )}</div>
        </section>
        <section class="card allocation-card">
          <div class="section-head">
            <div class="section-title">${icon("versions", 19)}持仓与权重</div>
            <span class="small muted">冻结后买入持有，不逐日调仓</span>
          </div>
          ${allocationBar(segments)}
          ${allocationLegend(segments)}
          <div class="holdings-header" style="margin-top:22px">
            <h3>股票明细</h3>
            <div class="search-box" style="min-width:200px">
              ${icon("search", 16)}
              <input class="input" id="holdingSearch" type="search" placeholder="搜索代码或名称" aria-label="搜索持仓" />
            </div>
          </div>
          ${
            holdings.length
              ? `<div class="table-scroll">
                  <table class="data-table">
                    <thead><tr><th>名称 / 代码</th><th class="right">组合权重</th></tr></thead>
                    <tbody id="holdingsBody">${holdingRows}</tbody>
                  </table>
                </div>
                <div class="chart-empty" id="holdingsEmpty" hidden>没有匹配的持仓</div>
                <div class="holdings-foot">
                  <span id="holdingCount">显示 ${Math.min(25, holdings.length)} / ${holdings.length} 只</span>
                  ${
                    holdings.length > 25
                      ? `<button class="btn btn-outline btn-sm" type="button" id="holdingsExpand">展开全部 ${holdings.length} 只</button>`
                      : ""
                  }
                </div>
                <div class="holdings-foot" style="border-top:1px dashed var(--line);padding-top:12px">
                  <span><span class="code-tag">CASH</span> 现金及未披露仓位</span>
                  <span class="weight-number">${fmtPct(cash, 2)}</span>
                </div>
                ${proxyRows}`
              : `<div style="margin-top:16px">${emptyState({
                  iconName: "versions",
                  title: "该版本没有股票权重",
                  text: "组合可能全部持有现金或代理资产。",
                })}</div>`
          }
        </section>
      </div>
      <div class="side-stack">
        <section class="card side-card">
          <div class="eyebrow">VERSION META</div>
          <h3 style="margin-top:8px">版本信息</h3>
          <dl class="meta-list">
            <div class="meta-row"><dt>运行 ID</dt><dd><a class="text-link mono" href="${runHref(version.run_id)}">${esc(version.run_id)}</a></dd></div>
            <div class="meta-row"><dt>候选 ID</dt><dd class="mono">${esc(version.candidate_id)}</dd></div>
            <div class="meta-row"><dt>研究基准日</dt><dd>${esc(fmtDate(version.as_of))}</dd></div>
            <div class="meta-row"><dt>冻结时间</dt><dd>${esc(fmtDateTime(version.frozen_at))}</dd></div>
            <div class="meta-row"><dt>监测起始日</dt><dd>${esc(fmtDate(version.monitor_start))}</dd></div>
            <div class="meta-row"><dt>拟合窗</dt><dd class="mono">${
              version.fit_window ? `${esc(version.fit_window.start)} ~ ${esc(version.fit_window.end)}` : "—"
            }</dd></div>
            <div class="meta-row"><dt>单日残差 / 累计阈值</dt><dd>${fmtPct(version.residual_threshold, 1)} / ${fmtPct(version.cumulative_threshold, 1)}</dd></div>
            <div class="meta-row"><dt>快照覆盖率</dt><dd>${fmtPct(version.snapshot?.coverage, 1)}</dd></div>
          </dl>
          ${run ? `<div class="side-actions"><a class="btn btn-outline btn-sm" href="${runHref(run.id)}">${icon("runs", 15)}打开原运行</a></div>` : ""}
        </section>
        <section class="card side-card">
          <div class="eyebrow">REPORTS</div>
          <h3 style="margin-top:8px">关联报告</h3>
          <div style="margin-top:8px">${reportsHtml}</div>
        </section>
        <section class="card side-card">
          <div class="eyebrow">MONITORING</div>
          <h3 style="margin-top:8px">日频监测</h3>
          ${monitorsHtml}
          ${
            monitors.length
              ? `<div class="side-actions"><a class="btn btn-outline btn-sm" href="#/monitor?version=${encodeURIComponent(
                  version.id,
                )}">${icon("monitor", 15)}查看全部监测</a></div>`
              : ""
          }
        </section>
        <div class="card card-pad-sm">
          ${callout(
            "warning",
            "组合是模型估计，不是基金真实持仓。当前版本不会自动交易；所有历史结果均不构成投资建议。",
            "alertTriangle",
          )}
        </div>
      </div>
    </div>
  </div>`);
  const root = $("#view .page");
  const rows = $$("[data-holding-row]", root);
  const search = $("#holdingSearch", root);
  const count = $("#holdingCount", root);
  const empty = $("#holdingsEmpty", root);
  const expand = $("#holdingsExpand", root);
  let expanded = false;
  const applyFilter = () => {
    const keyword = (search?.value || "").trim().toLowerCase();
    let shown = 0;
    rows.forEach((row, index) => {
      const match = !keyword || row.dataset.search.includes(keyword);
      const withinLimit = expanded || Boolean(keyword) || index < 25;
      row.hidden = !(match && withinLimit);
      if (!row.hidden) shown += 1;
    });
    if (count) {
      count.textContent = keyword
        ? `匹配 ${shown} / ${rows.length} 只`
        : `显示 ${shown} / ${rows.length} 只`;
    }
    if (empty) empty.hidden = !keyword || shown > 0;
    if (expand) expand.hidden = expanded || Boolean(keyword) || rows.length <= 25;
  };
  search?.addEventListener("input", applyFilter);
  expand?.addEventListener("click", () => {
    expanded = true;
    applyFilter();
  });
  const toggleSideBtn = $("#toggleVersionSideBtn", root);
  const versionLayout = $("#versionLayout", root);
  toggleSideBtn?.addEventListener("click", () => {
    state.versionSideCollapsed = !state.versionSideCollapsed;
    versionLayout?.classList.toggle("is-side-collapsed", state.versionSideCollapsed);
    toggleSideBtn.setAttribute("aria-expanded", String(!state.versionSideCollapsed));
    const label = toggleSideBtn.querySelector("span");
    if (label) label.textContent = state.versionSideCollapsed ? "展开侧栏" : "收起侧栏";
  });
}

/* ------------------------------------------------------------------ monitor */
function monitorCard(item) {
  const metrics = item.metrics || {};
  const contributions = Object.entries(metrics.contributions || {})
    .sort((a, b) => Math.abs(Number(b[1])) - Math.abs(Number(a[1])))
    .slice(0, 6);
  const maxAbs = Math.max(...contributions.map((entry) => Math.abs(Number(entry[1]))), 0.0001);
  return `<article class="card monitor-card">
    <div class="monitor-card-head">
      <div>
        <div class="monitor-date">MONITOR DATE · ${esc(fmtDate(metrics.monitor_date))}</div>
        <h3>日频残差监测</h3>
      </div>
      <div style="display:flex;flex-wrap:wrap;align-items:center;gap:7px">
        ${pill(metrics.alert_level, statusLabel(metrics.alert_level))}
        ${metrics.data_quality_ok === false ? pill("failed", "数据质量异常") : ""}
      </div>
    </div>
    <div class="monitor-metrics">
      <div class="monitor-metric"><span>基金收益</span><strong>${esc(fmtPct(metrics.fund_return, 2, true))}</strong></div>
      <div class="monitor-metric"><span>影子收益</span><strong>${esc(fmtPct(metrics.shadow_return, 2, true))}</strong></div>
      <div class="monitor-metric"><span>当日残差</span><strong>${esc(fmtPct(metrics.residual, 2, true))}</strong></div>
      <div class="monitor-metric"><span>累计残差</span><strong>${esc(fmtPct(metrics.cumulative_residual, 2, true))}</strong></div>
    </div>
    <div class="detail-id-row" style="margin-top:13px">
      <span class="chip">净值 ${esc(fmtNum(metrics.fund_nav, 4))}</span>
      <span class="chip">影子净值 ${esc(fmtNum(metrics.shadow_nav, 4))}</span>
      <span class="chip">对比日 ${esc(fmtDate(metrics.previous_date))}</span>
      <span class="chip">监测 ID <strong>${esc(metrics.monitor_id)}</strong></span>
    </div>
    ${
      contributions.length
        ? `<div class="section-head" style="margin:19px 0 0"><div class="small muted">主要残差贡献（按绝对贡献排序）</div></div>
           <div class="contrib-list">
             ${contributions
               .map(([symbol, value]) => {
                 const numeric = Number(value);
                 const width = Math.max(2, (Math.abs(numeric) / maxAbs) * 50);
                 return `<div class="contrib-row">
                   <span class="code-tag">${esc(symbol)}</span>
                   <div class="contrib-track"><span class="contrib-fill ${numeric < 0 ? "negative" : ""}" style="${
                     numeric < 0 ? `right:50%;width:${width.toFixed(2)}%` : `left:50%;width:${width.toFixed(2)}%`
                   }"></span></div>
                   <span class="num small">${esc(fmtPct(numeric, 3, true))}</span>
                 </div>`;
               })
               .join("")}
           </div>`
        : ""
    }
  </article>`;
}

async function pageMonitor(route, token) {
  const [versionsData, monitorsData] = await Promise.all([
    api.versions(state.profile),
    api.monitors(state.profile),
  ]);
  if (token !== state.renderToken) return;
  const frozen = (versionsData.versions || []).filter((version) => version.status === "frozen");
  const selectedId = route.query.version || state.monitorVersion || frozen[0]?.id || "";
  const selected = frozen.find((version) => version.id === selectedId) || frozen[0];
  state.monitorVersion = selected?.id || null;
  const profile = profileMeta();
  const isDemo = profile.engine === "demo";
  const llmReady = Boolean(state.health?.llm?.configured);
  const canRun = Boolean(selected) && (isDemo || llmReady);
  const headerActions = `<a class="btn btn-outline" href="#/versions">${icon("versions", 16)}冻结版本</a>`;
  if (!selected) {
    setView(`<div class="page">
      ${pageHeader(
        "DAILY MONITOR",
        "日频监测",
        "冻结之后采用买入持有口径，按交易日比较影子组合与目标基金净值，计算残差、贡献与预警。",
        headerActions,
      )}
      <div class="card card-pad">${emptyState({
        iconName: "monitor",
        title: "还没有可监测的冻结版本",
        text: "只有冻结状态的组合版本可以进入日频监测。先完成一次基金影子研究，再回到这里。",
        action: `<a class="btn btn-primary" href="#/research">${icon("play", 15)}去运行影子研究</a>`,
      })}</div>
    </div>`);
    return;
  }
  const today = todayISO();
  let defaultDate = today < selected.monitor_start ? selected.monitor_start : today;
  const fixtureEnd = isDemo ? addDays(selected.monitor_start, 20) : "";
  if (isDemo) {
    while (new Date(`${defaultDate}T00:00:00Z`).getUTCDay() % 6 === 0 && defaultDate < fixtureEnd) {
      defaultDate = addDays(defaultDate, 1);
    }
  }
  const monitors = (monitorsData.monitors || [])
    .filter((item) => item.version_id === selected.id)
    .sort((a, b) => String(a.metrics?.monitor_date).localeCompare(String(b.metrics?.monitor_date)));
  const chartItems = monitors.map((item) => ({
    label: fmtShortDate(item.metrics.monitor_date),
    value: item.metrics.cumulative_residual,
  }));
  const chartHtml =
    monitors.length >= 2
      ? `<section class="card card-pad">
          <div class="section-head">
            <div class="section-title">${icon("monitor", 19)}累计残差走势</div>
            <span class="small muted">${monitors.length} 个监测日</span>
          </div>
          ${lineChart(chartItems, { height: 190, emptyLabel: "至少需要两个监测日才能绘制走势" })}
        </section>`
      : "";
  const historyHtml = monitors.length
    ? monitors
        .slice()
        .reverse()
        .map(monitorCard)
        .join("")
    : `<div class="card card-pad">${emptyState({
        iconName: "monitor",
        title: "这个版本还没有监测记录",
        text: "选择监测日并执行一次监测。系统会刷新目标基金净值与持仓行情，计算当日及累计残差并生成日频简报。",
      })}</div>`;
  const configNotice = isDemo
    ? callout(
        "info",
        "<strong>离线演示：</strong>监测使用与演示研究相同的确定性 fixture，不访问网络。日期应选择 fixture 覆盖的交易日；演示引擎不会伪造缺失行情。",
        "info",
      )
    : llmReady
      ? callout(
          "success",
          `<strong>真实引擎已就绪：</strong>${esc(state.health?.llm?.model || "已配置模型")}。监测会刷新数据并生成日频简报，不调整冻结权重。`,
          "check",
        )
      : callout(
          "warning",
          "<strong>真实引擎尚未配置，暂时不能执行新的监测。</strong>已有历史监测记录仍可查看。完成 LLM / 数据源配置后重启服务即可提交。",
          "alertTriangle",
        );
  setView(`<div class="page">
    ${pageHeader(
      "DAILY MONITOR",
      "日频监测",
      "冻结之后采用买入持有口径，按交易日比较影子组合与目标基金净值，计算残差、贡献与预警；阈值在冻结时固定，不随当日结果临时调整。",
      headerActions,
    )}
    <div class="monitor-layout">
      <div class="stack">
        <section class="card monitor-block">
          <div class="section-head" style="margin-bottom:14px">
            <div class="section-title">${icon("play", 19)}执行一次监测</div>
            ${pill(selected.status)}
          </div>
          <div class="monitor-form-grid">
            <div class="field">
              <label class="field-label" for="monitorVersion">冻结版本</label>
              <select class="select" id="monitorVersion">
                ${frozen
                  .map(
                    (version) =>
                      `<option value="${esc(version.id)}" ${version.id === selected.id ? "selected" : ""}>${esc(
                        version.id,
                      )} · ${esc(version.title)}</option>`,
                  )
                  .join("")}
              </select>
              <div class="field-hint">只有 frozen 状态的版本可监测；切换版本会重新载入其监测记录。</div>
            </div>
            <div class="field">
              <label class="field-label" for="monitorDate">监测日</label>
              <input class="input" id="monitorDate" type="date" value="${defaultDate}" min="${esc(selected.monitor_start)}"${
                isDemo ? ` max="${esc(fixtureEnd)}"` : ""
              } />
              <div class="field-hint">${
                isDemo
                  ? `离线 fixture 覆盖 ${esc(fmtDate(selected.monitor_start))} 至 ${esc(fixtureEnd)} 的工作日。`
                  : `不得早于 monitor_start：${esc(fmtDate(selected.monitor_start))}。`
              }</div>
            </div>
          </div>
          <div class="selected-version">
            <div style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px">
              <h3>${esc(selected.title)}</h3>
              <button class="copy-inline" type="button" data-copy-text="${esc(selected.id)}">${icon("copy", 12)}复制版本 ID</button>
            </div>
            <div class="selected-meta">
              <span class="detail-id">${esc(selected.id)}</span>
              <span class="chip">候选 <strong>${esc(selected.candidate_id)}</strong></span>
              <span class="chip">截至 ${esc(fmtDate(selected.as_of))}</span>
              <span class="chip">股票 ${selected.stock_count} 只</span>
              <span class="chip">日收益 MSE ${esc(fmtMse(selected.metrics?.daily_mse))}</span>
            </div>
          </div>
          <div class="form-status">${configNotice}</div>
          <div class="form-actions">
            <button class="btn btn-primary btn-lg" type="button" data-action="start-monitor" data-busy-button="true" data-base-disabled="${
              canRun ? "false" : "true"
            }" ${canRun && !hasActiveJob() ? "" : "disabled"}>
              ${icon("play", 16)}执行日频监测
            </button>
            <span class="small muted">监测完成后会生成本次日频简报，不会改动冻结权重。</span>
          </div>
        </section>
        ${chartHtml}
        <div class="monitor-history">${historyHtml}</div>
      </div>
      <div class="stack">
        <section class="card card-pad">
          <div class="eyebrow">CALCULATION</div>
          <div class="section-title" style="margin-top:8px">残差口径</div>
          <div class="formula-card" style="margin-top:14px">
            <code>shadow_return = 当日影子净值 / 上一共同交易日影子净值 − 1
fund_return   = 当日基金净值 / 上一共同交易日基金净值 − 1
residual      = shadow_return − fund_return</code>
          </div>
          <div class="threshold-list">
            <div class="threshold-row"><span>单日残差阈值</span><strong>${fmtPct(selected.residual_threshold, 2)}</strong></div>
            <div class="threshold-row"><span>累计残差阈值</span><strong>${fmtPct(selected.cumulative_threshold, 2)}</strong></div>
            <div class="threshold-row"><span>监测起始日</span><strong>${esc(fmtDate(selected.monitor_start))}</strong></div>
          </div>
          <div style="margin-top:14px">${callout(
            "info",
            "预警使用冻结版本中保存的固定阈值，不根据当日结果调整。缺行情、缺净值或日期不连续时会显式失败，不会用前一日数据冒充当日更新。",
            "shield",
          )}</div>
        </section>
        <section class="card side-card">
          <div class="eyebrow">ALERT LEVELS</div>
          <h3 style="margin-top:8px">预警级别</h3>
          <div class="note-list">
            <div class="note-row">normal：单日与累计残差都在阈值内</div>
            <div class="note-row warn">watch / escalate：偏离扩大，需要复核</div>
            <div class="note-row danger">block_alert：触发阻断级别预警</div>
          </div>
          <div class="side-actions">
            <a class="btn btn-outline btn-sm" href="${versionHref(selected.id)}">${icon("versions", 15)}查看组合详情</a>
            <a class="btn btn-outline btn-sm" href="${runHref(selected.run_id)}">${icon("runs", 15)}查看原运行</a>
          </div>
        </section>
        <div class="card card-pad-sm">
          ${callout(
            "warning",
            "残差只表示影子组合与目标基金走势不一致，不能单独证明基金经理已经调仓；监测结果不构成交易建议。",
            "alertTriangle",
          )}
        </div>
      </div>
    </div>
  </div>`);
  bindMonitorPage(selected);
}

function bindMonitorPage(selected) {
  const versionSelect = $("#monitorVersion");
  versionSelect?.addEventListener("change", () => {
    state.monitorVersion = versionSelect.value;
    window.location.hash = `#/monitor?version=${encodeURIComponent(versionSelect.value)}`;
  });
  const start = $("[data-action='start-monitor']", view());
  start?.addEventListener("click", async () => {
    if (!selected) return;
    if (profileMeta().engine === "real" && !state.health?.llm?.configured) {
      toast("请先配置真实引擎", "warning");
      return;
    }
    const date = $("#monitorDate")?.value || "";
    if (!isValidDateInput(date)) {
      toast("请选择有效的监测日", "error");
      return;
    }
    if (date < selected.monitor_start) {
      toast(`监测日不得早于 ${selected.monitor_start}`, "error");
      return;
    }
    if (profileMeta().engine === "demo") {
      const fixtureEnd = addDays(selected.monitor_start, 20);
      if (new Date(`${date}T00:00:00Z`).getUTCDay() % 6 === 0) {
        toast("离线演示库只覆盖工作日，请选择周一至周五", "error");
        return;
      }
      if (date > fixtureEnd) {
        toast(`离线演示 fixture 仅覆盖到 ${fixtureEnd}`, "error");
        return;
      }
    }
    if (profileMeta().engine === "real") {
      const confirmed = await confirmAction({
        title: "执行真实日频监测？",
        message: `将对冻结版本 ${selected.id} 在 ${date} 执行监测。\n\n任务会刷新真实行情与基金净值、调用 LLM 生成日频简报，可能耗时数十秒到数分钟。`,
        confirmLabel: "开始监测",
      });
      if (!confirmed) return;
    }
    await launchJob({
      profile: state.profile,
      type: "monitor",
      version_id: selected.id,
      date,
    });
  });
}

/* ------------------------------------------------------------------ reports */
const RVIZ_MARKER = "__RVIZ_INTERACTIVE_MOUNT__";

function enrichStockChangeNames(markdown, symbolNames) {
  if (!markdown || !symbolNames || !Object.keys(symbolNames).length) return markdown;
  const sectionRe = /(^#{2,3}\s*[^\n]*(?:持仓变动|股票变动)[^\n]*\n)([\s\S]*?)(?=^#{1,3}\s+|$)/gm;
  return markdown.replace(sectionRe, (full, head, body) => {
    const enriched = body.replace(/(?<![\d.])(\d{6})(?![\d.])/g, (code, sym, offset, str) => {
      const name = symbolNames[sym];
      if (!name) return code;
      const after = str.slice(offset + code.length, offset + code.length + name.length + 6);
      if (after.includes(name)) return code;
      return `${sym} ${name}`;
    });
    return head + enriched;
  });
}

function prepareReportMarkdown(rawMarkdown, { hasViz, symbolNames }) {
  let md = String(rawMarkdown || "").replace(/^\s*#\s+[^\n]+\n(?:\s*\n)?/, "");
  md = enrichStockChangeNames(md, symbolNames);
  if (!hasViz) return md;
  // 移除文末或旧位置的静态图片行，统一由交互式组合可视化组件接管展示
  md = md.replace(/!\[[^\]]*最终组合收益率[^\]]*\]\([^)]+\)\s*/g, "");
  // 若原文已有空的「## 组合可视化」标题则去除重复标题
  md = md.replace(/^##\s*组合可视化\s*\n+(?=^#{2,3}\s+|$)/gm, "");
  // 精确插入到「一句话总结」之后、「数据边界」之前
  const boundaryMatch = md.match(/^#{2,3}\s*[^\n]*数据边界/m);
  if (boundaryMatch && boundaryMatch.index !== undefined) {
    const idx = boundaryMatch.index;
    return `${md.slice(0, idx).trimEnd()}\n\n${RVIZ_MARKER}\n\n${md.slice(idx).trimStart()}`;
  }
  const summaryMatch = md.match(/^#{2,3}\s*[^\n]*(?:一句话总结|执行摘要|核心结论)[^\n]*\n/m);
  if (summaryMatch && summaryMatch.index !== undefined) {
    const afterSummary = summaryMatch.index + summaryMatch[0].length;
    const rest = md.slice(afterSummary);
    const nextHead = rest.match(/^#{2,3}\s+/m);
    if (nextHead && nextHead.index !== undefined) {
      const idx = afterSummary + nextHead.index;
      return `${md.slice(0, idx).trimEnd()}\n\n${RVIZ_MARKER}\n\n${md.slice(idx).trimStart()}`;
    }
  }
  const firstHeading = md.match(/^#{2,3}\s+/m);
  if (firstHeading && firstHeading.index !== undefined && firstHeading.index > 0) {
    const idx = firstHeading.index;
    return `${md.slice(0, idx).trimEnd()}\n\n${RVIZ_MARKER}\n\n${md.slice(idx).trimStart()}`;
  }
  return `${RVIZ_MARKER}\n\n${md}`;
}

function renderInteractiveVizChart(host, payload) {
  const points = payload?.points || [];
  if (!payload?.available || !points.length) {
    host.innerHTML = `<div class="rviz-error">${esc(payload?.error || "暂无可用的组合收益率序列。")}</div>`;
    return;
  }
  const bench = payload.benchmark || {};
  const hasBench = Boolean(bench.available);
  const hasTarget = Boolean(payload.has_target_fund);
  const W = 780;
  const H_TOP = 215;
  const H_BOT = 68;
  const GAP = 16;
  const H = H_TOP + GAP + H_BOT;
  const pad = { top: 16, right: 18, bottom: 22, left: 52 };
  const innerW = W - pad.left - pad.right;

  const topVals = [0];
  points.forEach((p) => {
    if (isNumber(p.portfolio_cum)) topVals.push(Number(p.portfolio_cum) * 100);
    if (hasBench && isNumber(p.benchmark_cum)) topVals.push(Number(p.benchmark_cum) * 100);
    if (hasTarget && isNumber(p.target_cum)) topVals.push(Number(p.target_cum) * 100);
  });
  let minY = Math.min(...topVals);
  let maxY = Math.max(...topVals);
  if (Math.abs(maxY - minY) < 0.1) {
    minY -= 0.5;
    maxY += 0.5;
  } else {
    const margin = (maxY - minY) * 0.1;
    minY -= margin;
    maxY += margin;
  }
  const yOf = (pct) => pad.top + ((maxY - pct) / (maxY - minY)) * (H_TOP - pad.top - 10);
  const xOf = (i) => pad.left + (points.length === 1 ? innerW / 2 : (i / (points.length - 1)) * innerW);
  const zeroY = yOf(0);

  const buildPath = (key) => {
    let d = "";
    points.forEach((p, i) => {
      if (!isNumber(p[key])) return;
      const cmd = d ? "L" : "M";
      d += `${cmd}${xOf(i).toFixed(1)},${yOf(Number(p[key]) * 100).toFixed(1)} `;
    });
    return d.trim();
  };

  const devKey = hasBench ? "deviation_cum" : "target_deviation_cum";
  const devVals = points.map((p) => (isNumber(p[devKey]) ? Number(p[devKey]) * 100 : 0));
  const maxDev = Math.max(...devVals.map((v) => Math.abs(v)), 0.1);
  const botTop = H_TOP + GAP;
  const botMid = botTop + (H_BOT - pad.bottom) / 2;
  const botHalf = (H_BOT - pad.bottom) / 2 - 4;
  const barW = Math.max(2, Math.min(10, (innerW / Math.max(points.length, 1)) * 0.65));

  const devBars = points
    .map((p, i) => {
      const val = isNumber(p[devKey]) ? Number(p[devKey]) * 100 : 0;
      const h = (Math.abs(val) / maxDev) * botHalf;
      const y = val >= 0 ? botMid - h : botMid;
      const fill = val >= 0 ? "var(--green)" : "#c24136";
      return `<rect x="${(xOf(i) - barW / 2).toFixed(1)}" y="${y.toFixed(1)}" width="${barW.toFixed(1)}" height="${Math.max(1, h).toFixed(1)}" fill="${fill}" opacity="0.78" rx="1" />`;
    })
    .join("");

  const last = points[points.length - 1];
  const readoutHtml = (pt) => {
    const devCum = hasBench ? pt.deviation_cum : pt.target_deviation_cum;
    const devDaily = hasBench ? pt.deviation_daily : null;
    const devTitle = hasBench ? `相对${bench.name}偏离` : "相对目标基金偏离";
    return `
      <div class="rviz-metric"><span>交易日</span><strong class="num">${esc(pt.date)}</strong></div>
      <div class="rviz-metric"><span>组合当日 / 累计收益</span><strong class="num ${Number(pt.portfolio_daily || 0) >= 0 ? "is-pos" : "is-neg"}">${fmtPct(pt.portfolio_daily, 2, true)}</strong><em class="num">累计 ${fmtPct(pt.portfolio_cum, 2, true)}</em></div>
      ${
        hasBench
          ? `<div class="rviz-metric"><span>${esc(bench.name)}当日 / 累计</span><strong class="num">${fmtPct(pt.benchmark_daily, 2, true)}</strong><em class="num">累计 ${fmtPct(pt.benchmark_cum, 2, true)}</em></div>`
          : ""
      }
      <div class="rviz-metric"><span>${esc(devTitle)}</span><strong class="num ${Number(devCum || 0) >= 0 ? "is-pos" : "is-neg"}">${fmtPct(devCum, 2, true)}</strong>${
        isNumber(devDaily) ? `<em class="num">当日 ${fmtPct(devDaily, 2, true)}</em>` : ""
      }</div>
      ${
        hasTarget
          ? `<div class="rviz-metric"><span>目标基金当日 / 累计</span><strong class="num">${fmtPct(pt.target_daily, 2, true)}</strong><em class="num">累计 ${fmtPct(pt.target_cum, 2, true)}</em></div>`
          : ""
      }
    `;
  };

  host.innerHTML = `
    ${
      bench.error
        ? `<div class="rviz-warn">${icon("alertTriangle", 14)}<span>${esc(bench.error)}（当前仍完整展示组合与目标基金曲线）</span></div>`
        : ""
    }
    <div class="rviz-readout" id="rvizReadout">${readoutHtml(last)}</div>
    <div class="rviz-legend">
      <span><i style="background:var(--green)"></i>最终组合</span>
      ${hasBench ? `<span><i class="dashed" style="border-color:#d97706"></i>${esc(bench.name)} (${esc(bench.code)})</span>` : ""}
      ${hasTarget ? `<span><i style="background:#2563eb"></i>${esc(payload.target_fund_label || "目标基金")}</span>` : ""}
      <span class="rviz-legend-hint">移动鼠标沿曲线查看每日收益率与偏离程度</span>
    </div>
    <svg class="rviz-svg" viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMid meet">
      <line x1="${pad.left}" y1="${zeroY.toFixed(1)}" x2="${W - pad.right}" y2="${zeroY.toFixed(1)}" stroke="var(--line-strong)" stroke-dasharray="3 3" />
      ${hasTarget ? `<path d="${buildPath("target_cum")}" fill="none" stroke="#2563eb" stroke-width="1.8" opacity="0.85" />` : ""}
      ${hasBench ? `<path d="${buildPath("benchmark_cum")}" fill="none" stroke="#d97706" stroke-width="1.9" stroke-dasharray="5 3" />` : ""}
      <path d="${buildPath("portfolio_cum")}" fill="none" stroke="var(--green)" stroke-width="2.4" />
      <line x1="${pad.left}" y1="${botMid.toFixed(1)}" x2="${W - pad.right}" y2="${botMid.toFixed(1)}" stroke="var(--line)" />
      ${devBars}
      <text x="${pad.left - 8}" y="${pad.top + 4}" text-anchor="end" font-size="10.5" fill="var(--muted)" class="num">${maxY.toFixed(1)}%</text>
      <text x="${pad.left - 8}" y="${H_TOP - 8}" text-anchor="end" font-size="10.5" fill="var(--muted)" class="num">${minY.toFixed(1)}%</text>
      <text x="${pad.left - 8}" y="${botMid + 3}" text-anchor="end" font-size="10" fill="var(--muted)">偏离</text>
      <text x="${pad.left}" y="${H - 5}" font-size="10.5" fill="var(--muted)" class="num">${esc(points[0].date)}</text>
      <text x="${W - pad.right}" y="${H - 5}" text-anchor="end" font-size="10.5" fill="var(--muted)" class="num">${esc(last.date)}</text>
      <line id="rvizCross" x1="0" y1="${pad.top}" x2="0" y2="${H - pad.bottom}" stroke="var(--ink-soft)" stroke-dasharray="2 2" opacity="0" />
      <circle id="rvizDotP" cx="0" cy="0" r="4.5" fill="var(--green)" stroke="#fff" stroke-width="1.5" opacity="0" />
      <circle id="rvizDotB" cx="0" cy="0" r="4" fill="#d97706" stroke="#fff" stroke-width="1.4" opacity="0" />
      <circle id="rvizDotT" cx="0" cy="0" r="3.8" fill="#2563eb" stroke="#fff" stroke-width="1.4" opacity="0" />
    </svg>
  `;

  const svg = $(".rviz-svg", host);
  const cross = $("#rvizCross", host);
  const dotP = $("#rvizDotP", host);
  const dotB = $("#rvizDotB", host);
  const dotT = $("#rvizDotT", host);
  const readout = $("#rvizReadout", host);

  const updateHover = (idx) => {
    const pt = points[idx];
    if (!pt) return;
    const x = xOf(idx).toFixed(1);
    cross.setAttribute("x1", x);
    cross.setAttribute("x2", x);
    cross.setAttribute("opacity", "0.75");
    if (isNumber(pt.portfolio_cum)) {
      dotP.setAttribute("cx", x);
      dotP.setAttribute("cy", yOf(Number(pt.portfolio_cum) * 100).toFixed(1));
      dotP.setAttribute("opacity", "1");
    }
    if (hasBench && isNumber(pt.benchmark_cum)) {
      dotB.setAttribute("cx", x);
      dotB.setAttribute("cy", yOf(Number(pt.benchmark_cum) * 100).toFixed(1));
      dotB.setAttribute("opacity", "1");
    } else {
      dotB.setAttribute("opacity", "0");
    }
    if (hasTarget && isNumber(pt.target_cum)) {
      dotT.setAttribute("cx", x);
      dotT.setAttribute("cy", yOf(Number(pt.target_cum) * 100).toFixed(1));
      dotT.setAttribute("opacity", "1");
    } else {
      dotT.setAttribute("opacity", "0");
    }
    readout.innerHTML = readoutHtml(pt);
  };

  svg?.addEventListener("pointermove", (event) => {
    const rect = svg.getBoundingClientRect();
    const relX = ((event.clientX - rect.left) / rect.width) * W;
    const ratio = Math.max(0, Math.min(1, (relX - pad.left) / Math.max(innerW, 1)));
    const idx = Math.round(ratio * (points.length - 1));
    updateHover(idx);
  });
  svg?.addEventListener("pointerleave", () => {
    cross.setAttribute("opacity", "0");
    dotP.setAttribute("opacity", "0");
    dotB.setAttribute("opacity", "0");
    dotT.setAttribute("opacity", "0");
    readout.innerHTML = readoutHtml(last);
  });
}

async function mountReportInteractiveViz(detail, token) {
  const mount = $("#reportInteractiveViz");
  if (!mount || !detail?.has_visualization) return;
  const options = detail.benchmark_options || [
    { code: "000300", name: "沪深300" },
    { code: "000905", name: "中证500" },
    { code: "000852", name: "中证1000" },
    { code: "932000", name: "中证2000" },
    { code: "399006", name: "创业板指数" },
  ];
  let activeBench = detail.default_benchmark || "000905";

  mount.innerHTML = `
    <section class="rviz-card" aria-label="组合可视化交互图表">
      <div class="rviz-head">
        <div>
          <div class="eyebrow">PORTFOLIO VISUALIZATION</div>
          <h2>组合收益率与偏离度交互视图</h2>
        </div>
        <div class="rviz-bench-group" role="group" aria-label="选择对标基准指数">
          ${options
            .map(
              (opt) =>
                `<button type="button" class="rviz-bench-btn ${opt.code === activeBench ? "is-active" : ""}" data-bench-code="${esc(opt.code)}">${esc(opt.name)}</button>`,
            )
            .join("")}
        </div>
      </div>
      <div class="rviz-body" id="rvizBody"><div class="rviz-loading">正在加载组合收益率与基准指数数据…</div></div>
    </section>
  `;

  const body = $("#rvizBody", mount);
  const loadBench = async (code) => {
    activeBench = code;
    $$(".rviz-bench-btn", mount).forEach((btn) => {
      btn.classList.toggle("is-active", btn.dataset.benchCode === code);
      btn.disabled = true;
    });
    body.innerHTML = `<div class="rviz-loading">正在切换对标基准…</div>`;
    try {
      const payload = await api.reportVisualization(state.profile, detail.report.id, code);
      if (token !== state.renderToken) return;
      renderInteractiveVizChart(body, payload);
    } catch (error) {
      if (token !== state.renderToken) return;
      body.innerHTML = `<div class="rviz-error">${esc(error instanceof ApiError ? error.message : "加载可视化数据失败")}</div>`;
    } finally {
      $$(".rviz-bench-btn", mount).forEach((btn) => {
        btn.disabled = false;
      });
    }
  };

  mount.addEventListener("click", (event) => {
    const btn = event.target.closest("[data-bench-code]");
    if (!btn || btn.disabled || btn.dataset.benchCode === activeBench) return;
    loadBench(btn.dataset.benchCode);
  });

  await loadBench(activeBench);
}

function reportViewerHtml(detail, totalReports = 0) {
  const report = detail.report;
  const assets = detail.assets || [];
  const prepared = prepareReportMarkdown(detail.markdown || "", {
    hasViz: Boolean(detail.has_visualization),
    symbolNames: detail.symbol_names || {},
  });
  const markdown = renderMarkdown(prepared, { assets }).replace(
    new RegExp(`<p>${RVIZ_MARKER}</p>|${RVIZ_MARKER}`),
    '<div class="rviz-mount" id="reportInteractiveViz"></div>',
  );
  const assetCards = assets.length
    ? `<section class="report-foot">
        <h3>附件</h3>
        <div class="asset-grid">
          ${assets
            .map(
              (asset) => `<a class="asset-card" href="${esc(asset.url)}" ${
                asset.type === "data" || asset.type === "document" ? "download" : 'target="_blank" rel="noopener"'
              }>
                <span class="asset-icon">${icon(asset.type === "image" ? "eye" : "file", 16)}</span>
                <span style="min-width:0">
                  <strong>${esc(asset.name)}</strong>
                  <span>${esc(asset.type === "image" ? "图表" : asset.type === "data" ? "CSV 数据" : "附件")} · ${esc(
                    fileSize(asset.size),
                  )}</span>
                </span>
              </a>`,
            )
            .join("")}
        </div>
      </section>`
    : "";
  return `<article class="card report-viewer ${state.reportFullscreen ? "is-fullscreen" : ""}" id="reportViewer">
    <div class="report-viewer-head">
      <div style="min-width:0">
        <div class="report-kind-row">
          ${reportPill(report.type)}
          <span class="small muted">${esc(fmtDateTime(report.created_at))}</span>
          <span class="small muted">·</span>
          <a class="text-link small" href="${runHref(report.run_id)}">${esc(report.run_id)}</a>
        </div>
        <h1>${esc(report.title)}</h1>
        <div class="detail-id-row" style="margin-top:12px">
          <span class="detail-id">${esc(report.id)}</span>
          <button class="copy-inline" type="button" data-copy-text="${esc(report.id)}">${icon("copy", 12)}复制报告 ID</button>
          ${detail.run ? `<span class="chip">${esc(detail.run.title)}</span>` : ""}
        </div>
      </div>
      <div class="report-viewer-actions">
        <button class="btn btn-outline btn-sm" type="button" id="expandReportListBtn" ${state.reportsSidebarCollapsed ? "" : "hidden"}>${icon("panelLeft", 14)}展开报告列表 (${totalReports})</button>
        <button class="btn btn-outline btn-sm" type="button" id="toggleReportFullscreenBtn">${icon(state.reportFullscreen ? "minimize" : "maximize", 14)}<span>${state.reportFullscreen ? "退出全屏" : "全屏阅读"}</span></button>
        <a class="btn btn-outline btn-sm" href="${esc(detail.download_url)}">${icon("download", 14)}下载 Markdown</a>
        <a class="btn btn-outline btn-sm" href="${runHref(report.run_id)}">${icon("runs", 14)}查看运行</a>
        <button class="btn btn-danger-outline btn-sm" type="button" data-action="delete-report" data-report-id="${esc(report.id)}">${icon("trash", 14)}删除报告</button>
      </div>
    </div>
    <article class="markdown-body">${markdown}</article>
    ${assetCards}
    <div class="report-foot">
      ${callout(
        "warning",
        "报告内容由研究运行时生成；引用标签（如 [SNAP-…]、[VER-…]）指向快照、版本或证据索引。所有结论限于历史窗口与披露数据，不构成投资建议。",
        "alertTriangle",
      )}
    </div>
  </article>`;
}

async function pageReports(route, token) {
  const listData = await api.reports(state.profile);
  if (token !== state.renderToken) return;
  const reports = listData.reports || [];
  if (!reports.length) {
    state.reportFullscreen = false;
    setView(`<div class="page">
      ${pageHeader(
        "RESEARCH REPORTS",
        "报告中心",
        "阅读由报告编辑员生成的研究报告、策略建议与日频简报，并下载 Markdown 及 SVG / CSV 附件。",
        `<a class="btn btn-primary" href="#/research">${icon("play", 16)}新建研究</a>`,
      )}
      <div class="card card-pad">${emptyState({
        iconName: "reports",
        title: "报告中心还是空的",
        text:
          state.profile === "demo"
            ? "运行一次离线演示，系统会同时生成研究报告与下一交易日的简报。"
            : "完成一次研究后，报告、证据引用与图表附件会出现在这里。",
        action: `<a class="btn btn-primary" href="#/research">${icon("play", 15)}开始一次研究</a>`,
      })}</div>
    </div>`);
    return;
  }
  let selectedId = route.param || reports[0].id;
  const listed = reports.some((report) => report.id === selectedId);
  let detail = null;
  let detailError = null;
  try {
    detail = await api.report(state.profile, selectedId);
  } catch (error) {
    detailError = error;
  }
  if (token !== state.renderToken) return;
  if (!route.param) {
    window.history.replaceState(null, "", `#/reports/${encodeURIComponent(selectedId)}`);
    state.route.param = selectedId;
  }
  if (!listed && detail) {
    selectedId = detail.report.id;
  }
  const listHtml = reports
    .map((report) => {
      const search = `${report.title} ${report.id} ${report.run_id} ${report.type}`.toLowerCase();
      return `<a class="report-item ${report.id === selectedId ? "active" : ""}" href="${reportHref(
        report.id,
      )}" data-report-search="${esc(search)}">
        <div class="report-item-top">
          ${reportPill(report.type)}
          <span>${esc(fmtDate(report.created_at))}</span>
        </div>
        <h3>${esc(report.title)}</h3>
        <p>${esc(report.snippet)}</p>
      </a>`;
    })
    .join("");
  const viewer = detail
    ? reportViewerHtml(detail, reports.length)
    : `<article class="card report-viewer">${emptyState({
        iconName: "reports",
        title: "这份报告不在当前数据源中",
        text:
          detailError instanceof ApiError
            ? detailError.message
            : "它可能属于另一个数据源，或者已被移除。请从左侧选择当前数据源中的报告。",
        action: `<a class="btn btn-primary" href="#/reports">${icon("reports", 15)}查看报告列表</a>`,
      })}</article>`;
  setView(`<div class="page">
    ${pageHeader(
      "RESEARCH REPORTS",
      "报告中心",
      `${reports.length} 份研究报告与简报。左侧列表可收起，右侧支持全屏阅读与动态基准对比。`,
      `<a class="btn btn-outline" href="#/runs">${icon("runs", 16)}运行记录</a>`,
    )}
    <div class="reports-layout ${state.reportsSidebarCollapsed ? "is-sidebar-collapsed" : ""}" id="reportsLayout">
      <aside class="card report-sidebar" id="reportSidebar" aria-label="报告列表">
        <div class="report-sidebar-head">
          <h2>全部报告 <span class="small muted">(${reports.length})</span></h2>
          <button class="btn btn-outline btn-sm" type="button" id="collapseReportListBtn" title="收起全部报告列表">${icon("panelLeft", 13)}收起</button>
        </div>
        <div class="search-box">
          ${icon("search", 16)}
          <input class="input" id="reportSearch" type="search" placeholder="搜索标题、类型或 ID" aria-label="搜索报告" />
        </div>
        <div id="reportList">${listHtml}</div>
        <div class="chart-empty" id="reportListEmpty" hidden>没有匹配的报告</div>
      </aside>
      ${viewer}
    </div>
  </div>`);
  const search = $("#reportSearch");
  search?.addEventListener("input", () => {
    const keyword = search.value.trim().toLowerCase();
    const items = $$("[data-report-search]");
    let visible = 0;
    items.forEach((item) => {
      const match = !keyword || item.dataset.reportSearch.includes(keyword);
      item.hidden = !match;
      if (match) visible += 1;
    });
    const empty = $("#reportListEmpty");
    if (empty) empty.hidden = visible > 0;
  });

  const layout = $("#reportsLayout");
  const expandBtn = $("#expandReportListBtn");
  const collapseBtn = $("#collapseReportListBtn");
  const syncSidebarState = () => {
    layout?.classList.toggle("is-sidebar-collapsed", state.reportsSidebarCollapsed);
    if (expandBtn) expandBtn.hidden = !state.reportsSidebarCollapsed;
  };
  collapseBtn?.addEventListener("click", () => {
    state.reportsSidebarCollapsed = true;
    syncSidebarState();
  });
  expandBtn?.addEventListener("click", () => {
    state.reportsSidebarCollapsed = false;
    syncSidebarState();
  });

  const viewerEl = $("#reportViewer");
  const fsBtn = $("#toggleReportFullscreenBtn");
  const syncFullscreen = () => {
    viewerEl?.classList.toggle("is-fullscreen", state.reportFullscreen);
    document.body.classList.toggle("has-report-fullscreen", state.reportFullscreen);
    if (fsBtn) {
      fsBtn.innerHTML = `${icon(state.reportFullscreen ? "minimize" : "maximize", 14)}<span>${state.reportFullscreen ? "退出全屏" : "全屏阅读"}</span>`;
    }
  };
  fsBtn?.addEventListener("click", () => {
    state.reportFullscreen = !state.reportFullscreen;
    syncFullscreen();
  });
  const onEsc = (event) => {
    if (event.key === "Escape" && state.reportFullscreen) {
      state.reportFullscreen = false;
      syncFullscreen();
    }
  };
  window.addEventListener("keydown", onEsc);
  if (detail?.has_visualization) {
    mountReportInteractiveViz(detail, token);
  }
}

/* ------------------------------------------------------------------ audits */
function auditDetailHtml(data) {
  const audit = data.audit;
  const errors = audit.validation_errors || [];
  const raw = audit.raw_output || "";
  const parsed =
    audit.parsed_result === null || audit.parsed_result === undefined
      ? ""
      : JSON.stringify(audit.parsed_result, null, 2);
  return `<div class="audit-drawer-section">
      <div class="chips">
        ${pill(audit.status, audit.status_label || statusLabel(audit.status))}
        <span class="chip">角色 <strong>${esc(audit.agent_label)}</strong></span>
        <span class="chip">阶段 <strong>${esc(audit.stage_label)}</strong></span>
        <span class="chip">尝试 <strong>#${esc(String(audit.attempt))}</strong></span>
        <span class="chip">修复 <strong>${esc(String(audit.repair_count))}</strong> 次</span>
      </div>
    </div>
    <div class="audit-drawer-section">
      <h3>调用信息</h3>
      <dl class="meta-list">
        <div class="meta-row"><dt>审计 ID</dt><dd class="mono">${esc(audit.id)}</dd></div>
        <div class="meta-row"><dt>运行 ID</dt><dd><a class="text-link mono" href="${runHref(audit.run_id)}" data-route-link>${esc(
          audit.run_id,
        )}</a></dd></div>
        <div class="meta-row"><dt>开始时间</dt><dd>${esc(fmtDateTime(audit.started_at))}</dd></div>
        <div class="meta-row"><dt>结束时间</dt><dd>${esc(fmtDateTime(audit.finished_at))}</dd></div>
        ${
          data.run
            ? `<div class="meta-row"><dt>运行主题</dt><dd>${esc(data.run.title)}</dd></div>`
            : ""
        }
      </dl>
    </div>
    <div class="audit-drawer-section">
      <h3>校验错误</h3>
      ${
        errors.length
          ? `<div style="margin-top:10px">${callout(
              "danger",
              `<ol style="padding-left:18px;margin:0">${errors
                .map((item) => `<li>${esc(item)}</li>`)
                .join("")}</ol>`,
              "alertTriangle",
            )}</div>`
          : `<p class="small muted" style="margin-top:8px">本次调用没有记录校验错误。</p>`
      }
    </div>
    <div class="audit-drawer-section">
      <div class="section-head" style="margin-bottom:0">
        <h3>原始输出</h3>
        ${
          raw
            ? `<button class="copy-inline" type="button" data-copy-target="#auditRawOutput">${icon("copy", 12)}复制</button>`
            : ""
        }
      </div>
      <pre class="code-pre" id="auditRawOutput">${raw ? esc(raw) : "（本次调用没有原始输出）"}</pre>
    </div>
    <div class="audit-drawer-section">
      <div class="section-head" style="margin-bottom:0">
        <h3>解析结果</h3>
        ${
          parsed
            ? `<button class="copy-inline" type="button" data-copy-target="#auditParsedOutput">${icon("copy", 12)}复制</button>`
            : ""
        }
      </div>
      ${
        parsed
          ? `<pre class="code-pre" id="auditParsedOutput">${esc(parsed)}</pre>`
          : '<p class="small muted" style="margin-top:8px">本次调用没有记录可解析的 JSON 结果。</p>'
      }
    </div>`;
}

async function openAuditDetail(auditId) {
  try {
    const data = await api.audit(state.profile, auditId);
    const audit = data.audit;
    openDrawer({
      title: `${audit.agent_label} · ${audit.stage_label}`,
      subtitle: `${audit.run_id} · 尝试 #${audit.attempt} · 修复 ${audit.repair_count} 次`,
      content: auditDetailHtml(data),
      wide: true,
    });
  } catch (error) {
    toast(error instanceof ApiError ? error.message : "无法加载审计详情", "error");
  }
}

async function pageAudits(route, token) {
  const [auditsData, runsData] = await Promise.all([
    api.audits(state.profile),
    api.runs(state.profile),
  ]);
  if (token !== state.renderToken) return;
  const audits = (auditsData.audits || []).slice().sort((a, b) =>
    String(b.started_at).localeCompare(String(a.started_at)),
  );
  if (!audits.length) {
    setView(`<div class="page">
      ${pageHeader(
        "AUDIT TRAIL",
        "审计复盘",
        "查看每个研究角色的调用、原始输出、JSON 校验错误与修复次数。",
        `<a class="btn btn-outline" href="#/runs">${icon("runs", 16)}运行记录</a>`,
      )}
      <div class="card card-pad">${emptyState({
        iconName: "audits",
        title: "还没有审计记录",
        text:
          state.profile === "demo"
            ? "运行一次离线演示后，这里会记录每个角色的调用、校验与修复过程。"
            : "运行一次研究后，这里会记录每个角色的调用、校验与修复过程。",
        action: `<a class="btn btn-primary" href="#/research">${icon("play", 15)}开始一次研究</a>`,
      })}</div>
    </div>`);
    return;
  }
  const runs = runsData.runs || [];
  const runMap = Object.fromEntries(runs.map((run) => [run.id, run]));
  const auditRunIds = Array.from(new Set(audits.map((audit) => audit.run_id)));
  const abnormal = audits.filter((audit) => audit.status !== "ok").length;
  const retried = audits.filter((audit) => audit.repair_count > 0).length;
  const okCount = audits.filter((audit) => audit.status === "ok").length;
  const initialRun = route.query.run && audits.some((audit) => audit.run_id === route.query.run) ? route.query.run : "";
  const runOptions = auditRunIds
    .map((runId) => ({ id: runId, title: runMap[runId]?.title || runId }))
    .sort((a, b) => String(runMap[b.id]?.created_at || "").localeCompare(String(runMap[a.id]?.created_at || "")));
  const rows = audits
    .map((audit) => {
      const runTitle = runMap[audit.run_id]?.title || "";
      const searchText = [
        audit.agent_label,
        audit.agent,
        audit.stage_label,
        audit.run_id,
        runTitle,
        audit.status_label,
        statusLabel(audit.status),
        ...(audit.validation_errors || []),
      ]
        .join(" ")
        .toLowerCase();
      const errors = audit.validation_errors || [];
      return `<tr data-audit-row data-run="${esc(audit.run_id)}" data-search="${esc(searchText)}" data-abnormal="${
        audit.status !== "ok" ? "true" : "false"
      }">
        <td class="nowrap small muted">${esc(fmtDateTime(audit.started_at))}</td>
        <td><strong>${esc(audit.agent_label)}</strong></td>
        <td><span>${esc(audit.stage_label)}</span><div class="small muted">尝试 #${esc(
          String(audit.attempt),
        )}${audit.repair_count ? ` · 修复 ${audit.repair_count} 次` : ""}</div></td>
        <td><a class="text-link small" href="${runHref(audit.run_id)}">${esc(audit.run_id)}</a>${
          runTitle ? `<div class="small muted" style="max-width:200px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(runTitle)}</div>` : ""
        }</td>
        <td>${pill(audit.status, audit.status_label || statusLabel(audit.status))}</td>
        <td><div class="audit-errors ${errors.length ? "has-error" : ""}" title="${esc(errors.join("；"))}">${
          errors.length ? esc(errors.join("；")) : "—"
        }</div></td>
        <td class="right">
          <button class="icon-btn sm" type="button" data-audit-open="${esc(audit.id)}" aria-label="查看审计详情">${icon(
            "chevronRight",
            17,
          )}</button>
        </td>
      </tr>`;
    })
    .join("");
  setView(`<div class="page">
    ${pageHeader(
      "AUDIT TRAIL",
      "审计复盘",
      "逐条查看每个研究角色的调用、原始输出、JSON 校验错误与修复次数。这里展示的是实际运行记录，不是示例数据。",
      `<a class="btn btn-outline" href="#/runs">${icon("runs", 16)}运行记录</a>`,
    )}
    <div class="audit-summary">
      <div class="card audit-stat"><span>审计记录</span><strong>${audits.length}</strong></div>
      <div class="card audit-stat"><span>通过调用</span><strong>${okCount}</strong></div>
      <div class="card audit-stat"><span>异常 / 重试 / 阻断</span><strong>${abnormal}</strong></div>
      <div class="card audit-stat"><span>发生修复的调用</span><strong>${retried}</strong></div>
    </div>
    <div class="toolbar">
      <div class="search-box">
        ${icon("search", 17)}
        <input class="input" id="auditSearch" type="search" placeholder="搜索角色、阶段、运行或错误" aria-label="搜索审计记录" />
      </div>
      <select class="select" id="auditRunFilter" aria-label="按运行筛选" style="width:auto;max-width:340px">
        <option value="">全部运行</option>
        ${runOptions
          .map(
            (option) =>
              `<option value="${esc(option.id)}" ${option.id === initialRun ? "selected" : ""}>${esc(
                option.id,
              )} · ${esc(option.title)}</option>`,
          )
          .join("")}
      </select>
      <label class="chip" style="cursor:pointer">
        <input type="checkbox" id="auditOnlyAbnormal" /> 仅异常
      </label>
      <span class="toolbar-spacer"></span>
      <span class="small muted" id="auditVisibleCount">显示 ${audits.length} / ${audits.length}</span>
    </div>
    <div class="card audit-table-wrap">
      <div class="table-scroll">
        <table class="data-table audit-table">
          <thead><tr><th>时间</th><th>角色</th><th>阶段</th><th>运行</th><th>状态</th><th>校验错误</th><th></th></tr></thead>
          <tbody id="auditBody">${rows}</tbody>
        </table>
      </div>
      <div class="chart-empty" id="auditNoResults" hidden>没有匹配的审计记录</div>
    </div>
  </div>`);
  const search = $("#auditSearch");
  const runFilter = $("#auditRunFilter");
  const onlyAbnormal = $("#auditOnlyAbnormal");
  const visibleCount = $("#auditVisibleCount");
  const noResults = $("#auditNoResults");
  const rowEls = $$("[data-audit-row]");
  const applyFilters = () => {
    const keyword = (search?.value || "").trim().toLowerCase();
    const runId = runFilter?.value || "";
    const abnormalOnly = Boolean(onlyAbnormal?.checked);
    let shown = 0;
    rowEls.forEach((row) => {
      const match =
        (!keyword || row.dataset.search.includes(keyword)) &&
        (!runId || row.dataset.run === runId) &&
        (!abnormalOnly || row.dataset.abnormal === "true");
      row.hidden = !match;
      if (match) shown += 1;
    });
    if (visibleCount) visibleCount.textContent = `显示 ${shown} / ${rowEls.length}`;
    if (noResults) noResults.hidden = shown > 0;
  };
  search?.addEventListener("input", applyFilters);
  runFilter?.addEventListener("change", applyFilters);
  onlyAbnormal?.addEventListener("change", applyFilters);
  $("#auditBody")?.addEventListener("click", async (event) => {
    const target = event.target instanceof Element ? event.target : null;
    const button = target?.closest("[data-audit-open]");
    if (!button) return;
    button.disabled = true;
    await openAuditDetail(button.dataset.auditOpen);
    button.disabled = false;
  });
}

/* ------------------------------------------------------------------ runs */
async function pageRuns(route, token) {
  const data = await api.runs(state.profile);
  if (token !== state.renderToken) return;
  const runs = data.runs || [];
  if (!runs.length) {
    setView(`<div class="page">
      ${pageHeader(
        "RUN HISTORY",
        "运行记录",
        "每一次基金影子研究、自主策略建议与日频监测都对应一条可追溯的运行记录。",
        `<a class="btn btn-primary" href="#/research">${icon("plus", 16)}新建研究</a>`,
      )}
      <div class="card card-pad">${emptyState({
        iconName: "runs",
        title: "还没有研究运行",
        text:
          state.profile === "demo"
            ? "运行一次离线演示，查看完整研究、冻结与监测链路。"
            : "从基金影子研究或自主策略建议开始，运行记录会持续保存在本地数据库。",
        action: `<a class="btn btn-primary" href="#/research">${icon("play", 15)}开始一次研究</a>`,
      })}</div>
    </div>`);
    return;
  }
  const filterDefs = [
    ["all", "全部"],
    ["completed", "已完成"],
    ["abnormal", "异常"],
    ["active", "进行中"],
  ];
  const abnormalCount = runs.filter((item) => ["failed", "blocked"].includes(item.status)).length;
  const initialFilter = filterDefs.some(([key]) => key === route.query.status) ? route.query.status : "all";
  const cards = runs
    .map((run) => {
      const active = ["running", "created"].includes(run.status);
      const search = [
        run.id,
        run.title,
        run.task_mode,
        run.fund_code,
        run.reference_fund_code,
        run.user_request_text,
        run.stage_label,
        run.status_label,
      ]
        .filter(Boolean)
        .join(" ")
        .toLowerCase();
      return `<a class="card run-card" href="${runHref(run.id)}" data-run-row data-status="${esc(
        run.status,
      )}" data-search="${esc(search)}">
        <div class="run-card-title">
          <span class="run-dot ${toneForStatus(run.status)} ${active ? "pulse" : ""}" style="margin-top:6px"></span>
          <div style="min-width:0">
            <h3>${esc(run.title)}</h3>
            <div class="run-sub">
              ${pill(run.status, run.status_label || statusLabel(run.status))}
              <span class="chip">${run.task_mode === "fund_shadow" ? "基金影子" : "自主策略"}</span>
              <span class="detail-id">${esc(run.id)}</span>
              <span class="chip">${esc(run.stage_label || STAGE_LABELS[run.stage] || run.stage)}</span>
              <span class="detail-id">${run.report_count} 份报告</span>
            </div>
            ${run.error ? `<div class="run-card-error">${esc(run.error)}</div>` : ""}
          </div>
        </div>
        <div class="run-card-meta">
          <strong>${esc(fmtDateTime(run.created_at))}</strong>
          <span>${esc(run.subtitle)}</span>
          <span>${run.version_id ? `冻结 ${esc(run.version_id)}` : "尚未冻结版本"}</span>
        </div>
        <span class="run-card-actions">
          <button class="icon-btn sm icon-btn-danger" type="button" data-action="delete-run" data-run-id="${esc(run.id)}" title="删除此运行记录" aria-label="删除运行 ${esc(run.id)}">${icon("trash", 15)}</button>
          <span class="version-row-arrow run-card-arrow">${icon("arrowRight", 17)}</span>
        </span>
      </a>`;
    })
    .join("");
  setView(`<div class="page">
    ${pageHeader(
      "RUN HISTORY",
      "运行记录",
      `${runs.length} 条研究运行。完成、阻断、失败与中断的记录都会保留；点击进入可查看需求解析、候选、风控、时间线与审计入口。`,
      `${
        abnormalCount
          ? `<button class="btn btn-danger-outline" type="button" data-action="clear-abnormal-runs">${icon("trash", 15)}清理异常记录 (${abnormalCount})</button>`
          : ""
      }<a class="btn btn-outline" href="#/audits">${icon("audits", 16)}审计复盘</a><a class="btn btn-primary" href="#/research">${icon("plus", 16)}新建研究</a>`,
    )}
    <div class="toolbar">
      <div class="filter-pills" id="runFilters" role="group" aria-label="按状态筛选运行">
        ${filterDefs
          .map(
            ([key, label]) =>
              `<button class="filter-pill ${key === initialFilter ? "active" : ""}" type="button" data-run-filter="${key}">${esc(
                label,
              )}</button>`,
          )
          .join("")}
      </div>
      <span class="toolbar-spacer"></span>
      <div class="search-box">
        ${icon("search", 17)}
        <input class="input" id="runSearch" type="search" placeholder="搜索标题、基金代码或运行 ID" aria-label="搜索运行" />
      </div>
      <span class="small muted" id="runVisibleCount">显示 ${runs.length} / ${runs.length}</span>
    </div>
    <div class="run-list-wide" id="runList">${cards}</div>
    <div class="card card-pad" id="runEmpty" hidden style="margin-top:12px">
      ${emptyState({ iconName: "search", title: "没有匹配的运行记录", text: "换一个筛选条件或关键词试试。" })}
    </div>
  </div>`);
  let currentFilter = initialFilter;
  const cardsEls = $$("[data-run-row]");
  const search = $("#runSearch");
  const count = $("#runVisibleCount");
  const empty = $("#runEmpty");
  const apply = () => {
    const keyword = (search?.value || "").trim().toLowerCase();
    let shown = 0;
    cardsEls.forEach((card) => {
      const status = card.dataset.status;
      const filterMatch =
        currentFilter === "all" ||
        (currentFilter === "completed" && status === "completed") ||
        (currentFilter === "abnormal" && ["failed", "blocked"].includes(status)) ||
        (currentFilter === "active" && ["running", "created"].includes(status));
      const keywordMatch = !keyword || card.dataset.search.includes(keyword);
      const match = filterMatch && keywordMatch;
      card.hidden = !match;
      if (match) shown += 1;
    });
    if (count) count.textContent = `显示 ${shown} / ${cardsEls.length}`;
    if (empty) empty.hidden = shown > 0;
  };
  $("#runFilters")?.addEventListener("click", (event) => {
    const target = event.target instanceof Element ? event.target : null;
    const button = target?.closest("[data-run-filter]");
    if (!button) return;
    currentFilter = button.dataset.runFilter;
    $$("[data-run-filter]").forEach((item) => item.classList.toggle("active", item === button));
    apply();
  });
  search?.addEventListener("input", apply);
  apply();
}

function requestKvItems(detail) {
  const request = detail.request || {};
  const items = [];
  items.push(["任务模式", request.task_mode === "fund_shadow" ? "基金影子研究" : "自主策略建议"]);
  if (request.target_fund_code) items.push(["目标基金代码", request.target_fund_code]);
  if (request.target_fund_name) items.push(["目标基金名称", request.target_fund_name]);
  if (request.reference_fund_code) items.push(["参考基金代码", request.reference_fund_code]);
  items.push(["研究基准日", fmtDate(request.as_of)]);
  if (request.lookback_trading_days) items.push(["回看交易日", `${request.lookback_trading_days} 日`]);
  if (request.max_stock_weight !== undefined) items.push(["单票上限", fmtPct(request.max_stock_weight, 1)]);
  if (request.initial_capital) items.push(["期初资金", fmtWan(request.initial_capital)]);
  if (request.available_capital) items.push(["可用资金", fmtWan(request.available_capital)]);
  if (Array.isArray(request.universe) && request.universe.length) {
    items.push(["股票池", `${request.universe.length} 只（${request.universe.slice(0, 6).join("、")}${request.universe.length > 6 ? "…" : ""}）`]);
  }
  if (request.cash_range) items.push(["现金范围", `${fmtPct(request.cash_range[0], 0)} — ${fmtPct(request.cash_range[1], 0)}`]);
  if (request.fit_window) items.push(["拟合窗", `${request.fit_window.start} ~ ${request.fit_window.end}`]);
  if (request.validation_window) items.push(["验证窗", `${request.validation_window.start} ~ ${request.validation_window.end}`]);
  if (request.monitor_start) items.push(["监测起始", request.monitor_start]);
  return items;
}

function candidateCardHtml(candidate, verdict) {
  const metrics = candidate.metrics || {};
  const metricChips = [
    ["MSE", fmtMse(metrics.daily_mse)],
    ["总收益差", fmtPct(metrics.total_return_gap, 2, true)],
    ["年化波动", fmtPct(metrics.annualized_volatility, 1)],
    ["最大回撤", fmtPct(metrics.max_drawdown, 1)],
  ]
    .map(([label, value]) => `<span class="chip">${esc(label)} <strong class="num">${esc(value)}</strong></span>`)
    .join("");
  return `<div class="candidate-card">
    <div class="candidate-head">
      <div class="candidate-id"><strong>${esc(candidate.id)}</strong><span>${esc(candidate.owner_label)}</span></div>
      <div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center">
        ${verdict ? pill(verdict) : ""}
        <span class="chip">现金 ${fmtPct(candidate.cash_weight, 1)}</span>
        <span class="chip">${candidate.stock_count} 只股票</span>
      </div>
    </div>
    <div class="chips" style="margin-top:11px">${metricChips}</div>
    ${
      candidate.top_holdings?.length
        ? `<div class="chips" style="margin-top:9px">${candidate.top_holdings
            .map((holding) => `<span class="chip">${esc(holding.symbol)} <strong>${fmtPct(holding.weight, 1)}</strong></span>`)
            .join("")}</div>`
        : ""
    }
    <details class="candidate-details">
      <summary>候选说明与假设</summary>
      <p>${esc(candidate.rationale || "未提供候选说明。")}</p>
      ${
        candidate.assumptions?.length
          ? `<div class="note-list">${candidate.assumptions
              .map((item) => `<div class="note-row">${esc(item)}</div>`)
              .join("")}</div>`
          : ""
      }
      ${
        candidate.key_risks?.length
          ? `<div class="note-list">${candidate.key_risks
              .map((item) => `<div class="note-row warn">${esc(item)}</div>`)
              .join("")}</div>`
          : ""
      }
    </details>
  </div>`;
}

const RESUMABLE_RUN_STATUSES = ["blocked", "failed", "running", "created"];

function requestIsoDate(value) {
  if (!value) return "";
  const text = String(value);
  return /^\d{4}-\d{2}-\d{2}/.test(text) ? text.slice(0, 10) : "";
}

function requestNumber(value, fallback) {
  if (value === null || value === undefined || value === "") return fallback;
  const number = Number(value);
  return Number.isFinite(number) ? number : fallback;
}

async function handleResumeRun(runId) {
  if (!runId) return;
  const isDemo = state.profile === "demo" || profileMeta().engine === "demo";
  if (!isDemo && !state.health?.llm?.configured) {
    toast("真实引擎尚未配置 LLM，请先完成配置后再继续运行", "warning");
    return;
  }
  if (hasActiveJob()) {
    toast("已有任务正在运行，请等待完成后再继续运行", "warning");
    openJobDock({ expanded: true });
    return;
  }
  const confirmed = await confirmAction({
    title: "继续当前运行？",
    message: `将从已保存的阶段继续执行当前运行：已完成阶段会复用，不会重复冻结版本，也不会重复生成日报。\n\n${
      isDemo
        ? "离线演示库将在本地沙盒中继续执行，不访问网络，也不写入研究库。"
        : "继续运行会调用已配置的真实 LLM 与数据源，可能需要数分钟并消耗模型额度；不会操作真实账户。"
    }`,
    confirmLabel: "继续运行",
  });
  if (!confirmed) return;
  await launchJob({ profile: state.profile, type: "resume", run_id: runId });
}

async function handleRerunRun(runId) {
  if (!runId) return;
  const profile = state.profile;
  let detail;
  try {
    detail = await api.run(profile, runId);
  } catch (error) {
    toast(error instanceof ApiError ? error.message : "无法读取运行参数，请稍后重试", "error");
    return;
  }
  if (profile !== state.profile) return;
  const request = detail?.request || {};
  const asOf = requestIsoDate(request.as_of) || todayISO();
  const lookback = Math.min(
    250,
    Math.max(20, Math.round(requestNumber(request.lookback_trading_days, 90))),
  );
  const maxWeightPct = Math.min(
    100,
    Math.max(0, trimNumber(requestNumber(request.max_stock_weight, 0.2) * 100)),
  );
  if (request.task_mode === "fund_shadow") {
    state.researchForm = {
      fund_code: request.target_fund_code || state.researchForm.fund_code || "",
      fund_name: request.target_fund_name || "",
      as_of: asOf,
      lookback,
      max_weight_pct: maxWeightPct,
      capital_wan: trimNumber(requestNumber(request.initial_capital, 1000000) / 10000),
    };
    toast("已回填上次基金影子研究参数，可调整后重新提交", "success");
    if (state.currentRouteName === "research") {
      await handleRoute({ scroll: false });
    } else {
      window.location.hash = "#/research";
    }
    return;
  }
  const universe = Array.isArray(request.universe)
    ? request.universe.filter(Boolean).join(",")
    : String(request.universe || "");
  const availableCapital = requestNumber(request.available_capital, null);
  state.adviceForm = {
    text: request.user_request_text || "",
    reference: request.reference_fund_code || "",
    universe,
    capital_wan:
      availableCapital !== null && availableCapital > 0
        ? String(trimNumber(availableCapital / 10000))
        : "",
    volatility: request.volatility_tolerance || "",
    strategy: request.strategy_template || "",
    scope: request.investment_scope || "",
    notes: request.investment_notes || "",
    as_of: asOf,
    lookback,
    max_weight_pct: maxWeightPct,
  };
  toast("已回填上次自主策略建议参数，可调整后重新提交", "success");
  if (state.currentRouteName === "advice") {
    await handleRoute({ scroll: false });
  } else {
    window.location.hash = "#/advice";
  }
}

async function pageRunDetail(route, token) {
  const detail = await api.run(state.profile, route.param);
  if (token !== state.renderToken) return;
  const run = detail.run;
  const request = detail.request || {};
  const candidates = detail.candidates || [];
  const riskReviews = detail.risk_reviews || [];
  const reports = detail.reports || [];
  const version = detail.version;
  const audits = detail.audits || [];
  const snapshot = detail.snapshot;
  const parsed = detail.parsed_intent;
  const active = ["running", "created"].includes(run.status);
  const canResume = RESUMABLE_RUN_STATUSES.includes(run.status);
  const isDemoProfile = state.profile === "demo" || profileMeta().engine === "demo";
  const resumeDisabled = !isDemoProfile && !state.health?.llm?.configured;
  const resumeTitle = resumeDisabled
    ? "真实引擎尚未配置 LLM，请先完成配置后再继续运行"
    : "从已完成阶段继续执行，不会重复冻结版本或重复生成日报";
  const auditAbnormal = audits.filter((audit) => audit.status !== "ok").length;
  const verdictByCandidate = {};
  riskReviews.forEach((review) => {
    (review.candidate_reviews || []).forEach((candidateReview) => {
      verdictByCandidate[candidateReview.candidate_id] = candidateReview.verdict;
    });
  });
  const kvItems = requestKvItems(detail)
    .map(
      ([label, value]) =>
        `<div class="kv-item"><span>${esc(label)}</span><strong>${esc(value ?? "—")}</strong></div>`,
    )
    .join("");
  const parsedBlock = parsed
    ? `<div class="run-section" style="padding-top:0">
        <div class="section-head" style="margin-top:24px">
          <div class="section-title">${icon("spark", 18)}研究总监解析</div>
        </div>
        <p style="color:var(--ink-soft);line-height:1.85">${esc(parsed.summary || "未提供摘要。")}</p>
        ${
          parsed.core_conditions?.length
            ? `<div class="chips" style="margin-top:13px">${parsed.core_conditions
                .map((item) => `<span class="chip chip-green">${esc(item)}</span>`)
                .join("")}</div>`
            : ""
        }
        ${
          parsed.ambiguities?.length
            ? `<div class="note-list" style="margin-top:14px">${parsed.ambiguities
                .map((item) => `<div class="note-row warn"><span><strong>待确认：</strong>${esc(item)}</span></div>`)
                .join("")}</div>`
            : ""
        }
        ${
          parsed.assumptions?.length
            ? `<div class="note-list" style="margin-top:10px">${parsed.assumptions
                .map((item) => `<div class="note-row"><span><strong>运行时假设：</strong>${esc(item)}</span></div>`)
                .join("")}</div>`
            : ""
        }
      </div>`
    : "";
  const candidatesHtml = candidates.length
    ? `<div class="candidate-grid">${candidates
        .map((candidate) => candidateCardHtml(candidate, verdictByCandidate[candidate.id]))
        .join("")}</div>`
    : `<div style="margin-top:16px">${emptyState({
        iconName: "layers",
        title: "还没有生成候选组合",
        text: active ? "任务仍在推进中；候选会在各研究员阶段完成后写入数据库。" : "本次运行在候选生成前结束，或只走了锚定检查路径。",
      })}</div>`;
  const riskHtml = riskReviews.length
    ? riskReviews
        .map((review) => {
          const candidateLines = (review.candidate_reviews || [])
            .map(
              (item) =>
                `<div class="meta-row"><dt>${esc(item.candidate_id)}</dt><dd>${pill(item.verdict)}</dd></div>`,
            )
            .join("");
          return `<div class="risk-box">
            <div class="risk-box-head">
              <h4>${esc(STAGE_LABELS[review.stage] || review.stage)} · 风控审查</h4>
              ${review.overall_verdict ? pill(review.overall_verdict) : ""}
            </div>
            ${candidateLines ? `<dl class="meta-list">${candidateLines}</dl>` : ""}
            ${
              review.conditions?.length
                ? `<div class="note-list">${review.conditions
                    .map((item) => `<div class="note-row">${esc(item)}</div>`)
                    .join("")}</div>`
                : ""
            }
            ${
              review.blockers?.length
                ? `<div class="note-list">${review.blockers
                    .map((item) => `<div class="note-row danger"><span><strong>阻断：</strong>${esc(item)}</span></div>`)
                    .join("")}</div>`
                : ""
            }
            ${
              review.limitations?.length
                ? `<div class="note-list">${review.limitations
                    .map((item) => `<div class="note-row warn"><span><strong>限制：</strong>${esc(item)}</span></div>`)
                    .join("")}</div>`
                : ""
            }
          </div>`;
        })
        .join("")
    : `<div style="margin-top:16px">${emptyState({
        iconName: "audits",
        title: "尚无风控复核",
        text: "当研究进入风控阶段后，审查意见、条件与限制会显示在这里。",
      })}</div>`;
  const eventsHtml = (detail.events || [])
    .map(
      (event) => `<div class="timeline-item">
        <span class="timeline-dot ${toneForStatus(event.status)}"></span>
        <div class="timeline-main">
          <strong>${esc(event.stage_label || STAGE_LABELS[event.stage] || event.stage)}</strong>
          <span>${esc(event.status_label || statusLabel(event.status))}</span>
        </div>
        <span class="timeline-time">${esc(fmtDateTime(event.created_at))}</span>
      </div>`,
    )
    .join("");
  const snapshotHtml = snapshot
    ? `<section class="card side-card">
        <div class="eyebrow">DATA SNAPSHOT</div>
        <h3 style="margin-top:8px">数据快照</h3>
        <dl class="meta-list">
          ${
            snapshot.target_fund_name || snapshot.reference_fund_name
              ? `<div class="meta-row"><dt>基金名称</dt><dd>${esc(snapshot.target_fund_name || snapshot.reference_fund_name)}</dd></div>`
              : ""
          }
          ${snapshot.fund_type ? `<div class="meta-row"><dt>基金类型</dt><dd>${esc(snapshot.fund_type)}</dd></div>` : ""}
          ${
            snapshot.benchmark_index_name
              ? `<div class="meta-row"><dt>跟踪 / 对照指数</dt><dd>${esc(snapshot.benchmark_index_name)}（${esc(
                  snapshot.benchmark_index_code || "—",
                )}）</dd></div>`
              : ""
          }
          <div class="meta-row"><dt>完整持仓</dt><dd>${esc(String(snapshot.holding_count ?? "—"))} 只 · 权重 ${fmtPct(
            snapshot.holdings_weight,
            1,
          )}</dd></div>
          <div class="meta-row"><dt>数据覆盖率</dt><dd>${fmtPct(snapshot.coverage, 1)}</dd></div>
          <div class="meta-row"><dt>数据来源</dt><dd>${esc(snapshot.source || "—")}</dd></div>
        </dl>
        ${
          snapshot.warnings?.length
            ? `<div class="note-list">${snapshot.warnings
                .slice(0, 3)
                .map((item) => `<div class="note-row warn">${esc(item)}</div>`)
                .join("")}</div>`
            : ""
        }
        ${
          snapshot.benchmark_index_reason
            ? `<p class="small muted" style="margin-top:10px;line-height:1.7">${esc(snapshot.benchmark_index_reason)}</p>`
            : ""
        }
      </section>`
    : "";
  const versionHtml = version
    ? `<section class="card side-card">
        <div class="eyebrow">FROZEN VERSION</div>
        <h3 style="margin-top:8px">冻结组合</h3>
        <div class="detail-id-row" style="margin-top:10px">
          <span class="detail-id">${esc(version.id)}</span>
          ${pill(version.status)}
        </div>
        <div class="mini-holdings" style="margin-top:13px;padding-top:12px">
          <div class="mini-holding"><div class="mini-holding-name">日收益 MSE</div><div class="mini-holding-weight">${fmtMse(
            version.metrics?.daily_mse,
          )}</div></div>
          <div class="mini-holding"><div class="mini-holding-name">总收益差</div><div class="mini-holding-weight">${fmtPct(
            version.metrics?.total_return_gap,
            2,
            true,
          )}</div></div>
          <div class="mini-holding"><div class="mini-holding-name">股票权重数量</div><div class="mini-holding-weight">${
            version.stock_count
          } 只</div></div>
        </div>
        <div class="side-actions">
          <a class="btn btn-outline btn-sm" href="${versionHref(version.id)}">${icon("versions", 15)}打开冻结版本</a>
          <a class="btn btn-outline btn-sm" href="#/monitor?version=${encodeURIComponent(version.id)}">${icon(
            "monitor",
            15,
          )}进入日频监测</a>
        </div>
      </section>`
    : "";
  const reportsHtml = reports.length
    ? reports
        .map(
          (report) =>
            `<a class="mini-report-row" href="${reportHref(report.id)}">${icon("reports", 15)}<span>${esc(
              report.title,
            )}</span></a>`,
        )
        .join("")
    : '<p class="small muted">这次运行还没有生成报告。</p>';
  const resumeHint =
    "已完成阶段会复用，不会重复冻结版本，也不会重复生成日报。" +
    (resumeDisabled ? " 当前真实引擎尚未配置 LLM，完成配置后即可继续运行。" : "");
  const resumeButtonHtml = canResume
    ? `<button class="btn btn-primary" type="button" data-action="resume-run" data-run-id="${esc(run.id)}" data-busy-button="true" data-base-disabled="${
        resumeDisabled ? "true" : "false"
      }" ${resumeDisabled || hasActiveJob() ? "disabled" : ""} title="${esc(
        resumeTitle,
      )}">${icon("play", 16)}继续运行</button>`
    : "";
  const rerunButtonHtml = `<button class="btn btn-outline" type="button" data-action="rerun-run" data-run-id="${esc(
    run.id,
  )}" title="用本次运行的参数回填研究表单，调整后可再次提交">${icon("refresh", 16)}再次研究</button>`;
  const resumeAlertHtml = canResume
    ? `<div class="inline-alert">${icon("alertTriangle", 18)}<div>${
        active
          ? `<strong>该运行当前标记为运行中 / 已创建。</strong>如果页面顶部没有正在执行的任务，它可能是上一进程中断后留下的历史记录；可直接点击右上角“继续运行”恢复。${esc(
              resumeHint,
            )}`
          : `<strong>该运行处于${esc(
              run.status_label || statusLabel(run.status),
            )}状态。</strong>可点击右上角“继续运行”从已保存的阶段恢复。${esc(resumeHint)}`
      }</div></div>`
    : "";
  const reportIsPrimary = !canResume || resumeDisabled;
  setView(`<div class="page">
    <a class="detail-back" href="#/runs">${icon("arrowLeft", 15)}返回运行记录</a>
    <div class="detail-title-row">
      <div style="min-width:0">
        <div class="detail-id-row">
          ${pill(run.status, run.status_label || statusLabel(run.status))}
          <span class="detail-id">${esc(run.id)}</span>
          <button class="copy-inline" type="button" data-copy-text="${esc(run.id)}">${icon("copy", 12)}复制 ID</button>
          ${active ? `<span class="pill pill-blue"><i class="pill-dot"></i>${esc(run.stage_label || run.stage)}</span>` : ""}
        </div>
        <h1>${esc(run.title)}</h1>
        <div class="detail-id-row" style="margin-top:10px">
          <span class="chip">基准日 <strong>${esc(fmtDate(run.as_of))}</strong></span>
          <span class="chip">${run.task_mode === "fund_shadow" ? "基金影子研究" : "自主策略建议"}</span>
          ${version ? `<span class="chip">版本 <strong>${esc(version.id)}</strong></span>` : ""}
          <span class="chip">${reports.length} 份报告</span>
        </div>
      </div>
      <div class="page-actions">
        ${
          reports[0]
            ? `<a class="btn ${reportIsPrimary ? "btn-primary" : "btn-outline"}" href="${reportHref(
                reports[0].id,
              )}">${icon("reports", 16)}阅读报告</a>`
            : ""
        }
        ${resumeButtonHtml}
        ${
          canResume && resumeDisabled
            ? `<button class="btn btn-outline" type="button" data-open-config>${icon("sliders", 16)}如何配置？</button>`
            : ""
        }
        ${rerunButtonHtml}
        ${version ? `<a class="btn btn-outline" href="${versionHref(version.id)}">${icon("versions", 16)}冻结版本</a>` : ""}
        <a class="btn btn-outline" href="${auditHref(run.id)}">${icon("audits", 16)}审计 ${audits.length}</a>
        <button class="btn btn-danger-outline" type="button" data-action="delete-run" data-run-id="${esc(run.id)}" data-redirect="true">${icon("trash", 15)}删除记录</button>
      </div>
    </div>
    ${run.error ? `<div style="margin-bottom:18px">${callout("danger", `<strong>运行未完成：</strong>${esc(run.error)}`, "alertTriangle")}</div>` : ""}
    ${resumeAlertHtml}
    <div class="run-detail-layout">
      <div class="stack">
        <section class="card run-section">
          <div class="section-head">
            <div class="section-title">${icon("file", 19)}需求与解析</div>
            <span class="small muted">${esc(run.task_mode === "fund_shadow" ? "FUND SHADOW" : "PORTFOLIO BUILD")}</span>
          </div>
          ${
            request.user_request_text
              ? `<div class="intent-quote" style="white-space:pre-wrap">${esc(request.user_request_text)}</div>`
              : ""
          }
          <div class="kv-grid">${kvItems}</div>
          ${parsedBlock}
        </section>
        <section class="card run-section">
          <div class="section-head">
            <div class="section-title">${icon("layers", 19)}候选组合</div>
            <span class="small muted">${candidates.length} 个候选</span>
          </div>
          ${candidatesHtml}
        </section>
        <section class="card run-section">
          <div class="section-head">
            <div class="section-title">${icon("shield", 19)}风控审查</div>
            <span class="small muted">${riskReviews.length} 条审查</span>
          </div>
          ${riskHtml}
        </section>
        <section class="card run-section">
          <div class="section-head">
            <div class="section-title">${icon("clock", 19)}工作流时间线</div>
            <span class="small muted">${(detail.events || []).length} 个事件</span>
          </div>
          <div class="timeline">${
            eventsHtml || '<div class="chart-empty">还没有工作流事件</div>'
          }</div>
        </section>
      </div>
      <div class="side-stack">
        ${versionHtml}
        <section class="card side-card">
          <div class="eyebrow">AUDIT SIGNAL</div>
          <h3 style="margin-top:8px">审计概况</h3>
          <div class="side-large-num">${audits.length}<small>次调用</small></div>
          <dl class="meta-list">
            <div class="meta-row"><dt>异常 / 重试 / 阻断</dt><dd>${auditAbnormal}</dd></div>
            <div class="meta-row"><dt>发生修复的调用</dt><dd>${audits.filter((audit) => audit.repair_count > 0).length}</dd></div>
          </dl>
          <div class="side-actions">
            <a class="btn btn-outline btn-sm" href="${auditHref(run.id)}">${icon("audits", 15)}查看审计记录</a>
          </div>
        </section>
        ${snapshotHtml}
        <section class="card side-card">
          <div class="eyebrow">REPORTS</div>
          <h3 style="margin-top:8px">关联报告</h3>
          <div style="margin-top:4px">${reportsHtml}</div>
        </section>
      </div>
    </div>
  </div>`);
}

const PAGE_RENDERERS = {
  dashboard: pageDashboard,
  research: pageResearch,
  advice: pageAdvice,
  versions: pageVersions,
  monitor: pageMonitor,
  reports: pageReports,
  audits: pageAudits,
  runs: pageRuns,
};

// 路由中的 /versions/:id、/reports/:id、/runs/:id 与列表页共用同一渲染器。
// 通过包装一层来区分列表与详情，同时保持导航高亮不变。
PAGE_RENDERERS.versions = async (route, token) => {
  if (route.param) return pageVersionDetail(route, token);
  return pageVersions(route, token);
};
PAGE_RENDERERS.reports = pageReports;
PAGE_RENDERERS.runs = async (route, token) => {
  if (route.param) return pageRunDetail(route, token);
  return pageRuns(route, token);
};

init();
