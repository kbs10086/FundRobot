import { icon } from "./icons.js";

export function esc(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

export function isNumber(value) {
  return value !== null && value !== undefined && value !== "" && Number.isFinite(Number(value));
}

export function fmtPct(value, digits = 2, signed = false) {
  if (!isNumber(value)) return "—";
  const number = Number(value) * 100;
  const sign = signed && number > 0 ? "+" : "";
  return `${sign}${number.toFixed(digits)}%`;
}

export function fmtNum(value, digits = 2) {
  if (!isNumber(value)) return "—";
  return Number(value).toLocaleString("zh-CN", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
}

export function fmtMse(value) {
  if (!isNumber(value)) return "—";
  const number = Number(value);
  if (number === 0) return "0";
  if (Math.abs(number) < 0.0001) {
    return number.toExponential(2).replace("e-", "e−");
  }
  return number.toFixed(6);
}

export function fmtMoney(value, digits = 0) {
  if (!isNumber(value)) return "—";
  return `¥${Number(value).toLocaleString("zh-CN", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  })}`;
}

export function fmtWan(value, digits = 0) {
  if (!isNumber(value)) return "—";
  const wan = Number(value) / 10000;
  return `${wan.toLocaleString("zh-CN", {
    minimumFractionDigits: digits,
    maximumFractionDigits: 2,
  })} 万`;
}

function shanghaiString(value, withTime = true) {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  const formatted = date.toLocaleString("sv-SE", {
    timeZone: "Asia/Shanghai",
    hour12: false,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
  return withTime ? formatted.slice(0, 16) : formatted.slice(0, 10);
}

export function fmtDateTime(value) {
  return shanghaiString(value, true) || "—";
}

export function fmtDate(value) {
  if (!value) return "—";
  if (/^\d{4}-\d{2}-\d{2}$/.test(String(value))) return String(value);
  return shanghaiString(value, false) || "—";
}

export function fmtShortDate(value) {
  const text = fmtDate(value);
  if (text === "—") return text;
  return text.slice(5);
}

export function fmtTime(value) {
  const text = shanghaiString(value, true);
  return text ? text.slice(11, 16) : "—";
}

export function todayISO() {
  return new Intl.DateTimeFormat("en-CA", {
    timeZone: "Asia/Shanghai",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).format(new Date());
}

export function addDays(isoDate, days) {
  const date = new Date(`${isoDate}T00:00:00Z`);
  if (Number.isNaN(date.getTime())) return isoDate;
  date.setUTCDate(date.getUTCDate() + days);
  const year = date.getUTCFullYear();
  const month = String(date.getUTCMonth() + 1).padStart(2, "0");
  const day = String(date.getUTCDate()).padStart(2, "0");
  return `${year}-${month}-${day}`;
}

export function nextWeekday(isoDate) {
  let candidate = addDays(isoDate, 1);
  for (let index = 0; index < 4; index += 1) {
    const day = new Date(`${candidate}T00:00:00Z`).getUTCDay();
    if (day !== 0 && day !== 6) return candidate;
    candidate = addDays(candidate, 1);
  }
  return candidate;
}

export function fileSize(bytes) {
  if (!isNumber(bytes)) return "";
  const number = Number(bytes);
  if (number < 1024) return `${number} B`;
  if (number < 1024 * 1024) return `${(number / 1024).toFixed(1)} KB`;
  return `${(number / 1024 / 1024).toFixed(1)} MB`;
}

export const STATUS_LABELS = {
  created: "已创建",
  queued: "排队中",
  running: "运行中",
  resuming: "恢复中",
  completed: "已完成",
  blocked: "已阻断",
  failed: "失败",
  cancelled: "已终止",
  ok: "通过",
  retrying: "修复重试",
  approve: "通过",
  approve_with_conditions: "附条件通过",
  reject: "拒绝",
  normal: "正常",
  watch: "关注",
  escalate: "升级",
  block_alert: "阻断预警",
  frozen: "已冻结",
  retired: "已退役",
};

export function statusLabel(status) {
  return STATUS_LABELS[status] || status || "—";
}

export function toneForStatus(status) {
  if (["completed", "ok", "approve", "normal", "frozen"].includes(status)) return "green";
  if (["running", "resuming", "created", "queued"].includes(status)) return "blue";
  if (["blocked", "cancelled", "watch", "approve_with_conditions", "retrying"].includes(status)) return "amber";
  if (["failed", "reject", "block_alert", "escalate"].includes(status)) return "red";
  return "neutral";
}

export function pill(status, label = statusLabel(status), extraClass = "") {
  return `<span class="pill pill-${toneForStatus(status)} ${extraClass}"><i class="pill-dot"></i>${esc(label)}</span>`;
}

export const STAGE_LABELS = {
  queued: "等待启动",
  intake: "需求校验与解析",
  data_snapshot: "数据快照",
  snapshot: "数据快照",
  data_request: "补充数据",
  anchor_check: "锚定组合检查",
  simulation_2: "权重优化",
  simulation_3: "行业贴合",
  discussion: "排序与投票",
  pre_selection: "选前风控审查",
  ledger_freeze: "冻结虚拟账本",
  full_report: "完整报告",
  short_report: "简短报告",
  advice_report: "策略建议报告",
  stock_selection: "选股条件构建",
  factor_research: "因子挖掘",
  daily_refresh: "日频数据刷新",
  monitor_review: "监测复核",
  daily_brief: "日频简报",
};

export const REPORT_TYPE_LABELS = {
  full_report: "完整报告",
  short_report: "简短报告",
  advice_report: "策略建议",
  daily_brief: "日频简报",
};

export const JOB_TYPE_LABELS = {
  research: "真实研究",
  advise: "策略建议",
  demo_smoke: "离线演示",
  monitor: "日频监测",
  resume: "恢复运行",
  sync: "数据预取",
};

export function emptyState({ iconName = "spark", title, text = "", action = "" }) {
  return `<div class="empty-state">
    <div class="empty-icon">${icon(iconName, 26)}</div>
    <h3>${esc(title)}</h3>
    ${text ? `<p>${esc(text)}</p>` : ""}
    ${action ? `<div class="empty-action">${action}</div>` : ""}
  </div>`;
}

export function allocationBar(segments) {
  const visible = segments.filter((item) => Number(item.weight) > 0.00001);
  const total = visible.reduce((sum, item) => sum + Number(item.weight), 0) || 1;
  if (!visible.length) return '<div class="alloc-bar alloc-empty"></div>';
  return `<div class="alloc-bar" role="img" aria-label="组合权重分布">
    ${visible
      .map(
        (item, idx) =>
          `<span class="alloc-seg seg-${item.tone || 1}" data-seg-idx="${idx}" data-label="${esc(item.label)}" data-weight="${esc(fmtPct(item.weight))}" style="width:${(
            (Number(item.weight) / total) *
            100
          ).toFixed(3)}%" title="${esc(item.label)} ${fmtPct(item.weight)}"></span>`,
      )
      .join("")}
  </div>`;
}

export function metricBlock(label, value, sub = "", tone = "") {
  return `<div class="metric ${tone ? `metric-${tone}` : ""}">
    <div class="metric-label">${esc(label)}</div>
    <div class="metric-value">${esc(value)}</div>
    ${sub ? `<div class="metric-sub">${esc(sub)}</div>` : ""}
  </div>`;
}

export function toast(message, type = "info") {
  const host = document.getElementById("toasts");
  if (!host) return;
  const node = document.createElement("div");
  node.className = `toast toast-${type}`;
  const iconName =
    type === "success" ? "check" : type === "error" ? "alertTriangle" : "info";
  node.innerHTML = `<span class="toast-icon">${icon(iconName, 16)}</span><span>${esc(message)}</span>`;
  host.appendChild(node);
  while (host.children.length > 4) host.removeChild(host.firstElementChild);
  window.setTimeout(() => {
    node.classList.add("toast-out");
    window.setTimeout(() => node.remove(), 220);
  }, type === "error" ? 6500 : 4200);
}

export async function copyText(text) {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
    } else {
      const area = document.createElement("textarea");
      area.value = text;
      area.style.position = "fixed";
      area.style.opacity = "0";
      document.body.appendChild(area);
      area.select();
      document.execCommand("copy");
      area.remove();
    }
    return true;
  } catch {
    return false;
  }
}

export function openDrawer({ title, subtitle = "", content = "", wide = false }) {
  const layer = document.getElementById("drawerLayer");
  const panel = document.getElementById("drawerPanel");
  if (!layer || !panel) return;
  panel.className = `drawer-panel${wide ? " drawer-wide" : ""}`;
  panel.innerHTML = `<header class="drawer-head">
      <div>
        <div class="eyebrow">DETAIL</div>
        <h2>${esc(title)}</h2>
        ${subtitle ? `<p class="drawer-sub">${esc(subtitle)}</p>` : ""}
      </div>
      <button class="icon-btn" type="button" data-drawer-close aria-label="关闭面板">${icon("x", 20)}</button>
    </header>
    <div class="drawer-body">${content}</div>`;
  layer.hidden = false;
  document.body.classList.add("no-scroll");
  requestAnimationFrame(() => layer.classList.add("is-open"));
  panel.querySelector("[data-drawer-close]")?.focus();
}

export function closeDrawer() {
  const layer = document.getElementById("drawerLayer");
  if (!layer || layer.hidden) return;
  layer.classList.remove("is-open");
  document.body.classList.remove("no-scroll");
  window.setTimeout(() => {
    layer.hidden = true;
    const panel = document.getElementById("drawerPanel");
    if (panel) panel.innerHTML = "";
  }, 180);
}

export function confirmAction({
  title,
  message,
  confirmLabel = "确认",
  cancelLabel = "取消",
  tone = "primary",
}) {
  return new Promise((resolve) => {
    const dialog = document.getElementById("confirmDialog");
    if (!dialog || typeof dialog.showModal !== "function") {
      resolve(window.confirm(`${title}\n\n${message}`));
      return;
    }
    dialog.innerHTML = `<form method="dialog" class="confirm-card">
      <div class="confirm-mark confirm-${tone}">${icon(tone === "danger" ? "alertTriangle" : "info", 22)}</div>
      <h2>${esc(title)}</h2>
      <p>${esc(message)}</p>
      <div class="confirm-actions">
        <button class="btn btn-quiet" value="cancel" type="submit">${esc(cancelLabel)}</button>
        <button class="btn btn-primary" value="confirm" type="submit">${esc(confirmLabel)}</button>
      </div>
    </form>`;
    let settled = false;
    const finish = (value) => {
      if (settled) return;
      settled = true;
      dialog.removeEventListener("close", onClose);
      dialog.removeEventListener("click", onBackdrop);
      if (dialog.open) dialog.close();
      resolve(value);
    };
    const onClose = () => finish(dialog.returnValue === "confirm");
    const onBackdrop = (event) => {
      if (event.target === dialog) finish(false);
    };
    dialog.addEventListener("close", onClose);
    dialog.addEventListener("click", onBackdrop);
    dialog.returnValue = "cancel";
    dialog.showModal();
  });
}

export function lineChart(
  values,
  { width = 640, height = 180, formatValue = (v) => fmtPct(v, 2, true), emptyLabel = "暂无数据" } = {},
) {
  const data = (values || []).filter((item) => isNumber(item.value));
  if (data.length < 2) {
    return `<div class="chart-empty">${esc(emptyLabel)}</div>`;
  }
  const padding = { top: 18, right: 18, bottom: 28, left: 50 };
  const innerWidth = width - padding.left - padding.right;
  const innerHeight = height - padding.top - padding.bottom;
  const ys = data.map((item) => Number(item.value));
  let min = Math.min(...ys);
  let max = Math.max(...ys);
  if (min === max) {
    min -= 0.01;
    max += 0.01;
  }
  const pad = (max - min) * 0.15;
  min -= pad;
  max += pad;
  const x = (index) => padding.left + (index / (data.length - 1)) * innerWidth;
  const y = (value) =>
    padding.top + ((max - value) / (max - min)) * innerHeight;
  const line = data
    .map((item, index) => `${index === 0 ? "M" : "L"}${x(index).toFixed(1)},${y(Number(item.value)).toFixed(1)}`)
    .join(" ");
  const baseY = min < 0 && max > 0 ? y(0) : padding.top + innerHeight;
  const area = `${line} L${x(data.length - 1).toFixed(1)},${baseY.toFixed(1)} L${x(0).toFixed(1)},${baseY.toFixed(1)} Z`;
  const gradId = `cg-${Math.random().toString(36).slice(2, 8)}`;
  const zeroY = y(0);
  const ticks = [0, 0.5, 1].map((ratio) => max - (max - min) * ratio);
  const labelEvery = Math.max(1, Math.ceil(data.length / 5));
  return `<div class="chart-wrap">
    <svg class="line-chart" viewBox="0 0 ${width} ${height}" role="img" aria-label="累计残差走势">
      <defs>
        <linearGradient id="${gradId}" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="#17765a" stop-opacity="0.22"/>
          <stop offset="100%" stop-color="#17765a" stop-opacity="0.01"/>
        </linearGradient>
      </defs>
      ${ticks
        .map(
          (tick) =>
            `<line class="chart-grid" x1="${padding.left}" y1="${y(tick).toFixed(1)}" x2="${width - padding.right}" y2="${y(tick).toFixed(1)}"/>` +
            `<text class="chart-tick" x="${padding.left - 8}" y="${(y(tick) + 4).toFixed(1)}" text-anchor="end">${esc(formatValue(tick))}</text>`,
        )
        .join("")}
      ${
        min < 0 && max > 0
          ? `<line class="chart-zero" x1="${padding.left}" y1="${zeroY.toFixed(1)}" x2="${width - padding.right}" y2="${zeroY.toFixed(1)}"/>`
          : ""
      }
      <path class="chart-area" d="${area}" fill="url(#${gradId})"/>
      <line class="chart-crosshair" x1="${padding.left}" y1="${padding.top}" x2="${padding.left}" y2="${padding.top + innerHeight}"/>
      <path class="chart-line" d="${line}"/>
      ${data
        .map(
          (item, index) =>
            `<circle class="chart-point" data-idx="${index}" data-label="${esc(item.label || "")}" data-val="${esc(formatValue(Number(item.value)))}" cx="${x(index).toFixed(1)}" cy="${y(Number(item.value)).toFixed(1)}" r="3"><title>${esc(item.label || "")} ${esc(formatValue(Number(item.value)))}</title></circle>`,
        )
        .join("")}
      ${data
        .map((item, index) =>
          index % labelEvery === 0 || index === data.length - 1
            ? `<text class="chart-tick" x="${x(index).toFixed(1)}" y="${height - 7}" text-anchor="middle">${esc(item.label || "")}</text>`
            : "",
        )
        .join("")}
    </svg>
    <div class="chart-tooltip" aria-hidden="true"></div>
  </div>`;
}
