import { icon } from "./icons.js";

const REDUCED_MOTION =
  typeof window !== "undefined" &&
  window.matchMedia &&
  window.matchMedia("(prefers-reduced-motion: reduce)").matches;

const COMMANDS = [
  { group: "页面导航", id: "nav-dashboard", title: "总览 Dashboard", sub: "全局指标、最新冻结组合与近期运行", icon: "dashboard", keywords: "dashboard zonglan home 首页 总览", action: () => navigate("#/dashboard") },
  { group: "页面导航", id: "nav-research", title: "基金影子研究", sub: "以完整披露持仓为锚，量化拟合与调仓检验", icon: "research", keywords: "research shadow fund 基金 影子 研究", action: () => navigate("#/research") },
  { group: "页面导航", id: "nav-advice", title: "自主策略建议", sub: "自然语言意向解析、选股条件与因子挖掘", icon: "advice", keywords: "advice portfolio strategy factor 自主 策略 因子 建议", action: () => navigate("#/advice") },
  { group: "页面导航", id: "nav-versions", title: "冻结版本", sub: "查看已冻结组合权重、指标与虚拟账本", icon: "versions", keywords: "versions frozen portfolio 冻结 版本 持仓", action: () => navigate("#/versions") },
  { group: "页面导航", id: "nav-monitor", title: "日频监测", sub: "买入持有口径追踪日频残差与偏离预警", icon: "monitor", keywords: "monitor daily residual 日频 监测 残差", action: () => navigate("#/monitor") },
  { group: "页面导航", id: "nav-reports", title: "报告中心", sub: "阅读 Markdown 报告与 SVG / CSV 可视化附件", icon: "reports", keywords: "reports markdown svg csv 报告 图表", action: () => navigate("#/reports") },
  { group: "页面导航", id: "nav-audits", title: "审计复盘", sub: "按角色与阶段回溯 LLM 原始输出与校验记录", icon: "audits", keywords: "audits llm log 审计 复盘", action: () => navigate("#/audits") },
  { group: "页面导航", id: "nav-runs", title: "运行记录", sub: "查看任务状态、断点继续运行或再次研究", icon: "runs", keywords: "runs history resume 运行 记录 恢复", action: () => navigate("#/runs") },
  { group: "快捷操作", id: "act-jobs", title: "打开任务记录抽屉", sub: "查看后台任务日志与状态", icon: "clock", keywords: "jobs task history 任务 记录 日志", action: () => document.getElementById("jobHistoryBtn")?.click() },
  { group: "快捷操作", id: "act-main", title: "切换至「研究库」", sub: "读取本地真实研究数据库与配置", icon: "database", keywords: "main real profile 研究库 真实", action: () => document.querySelector('#sourceSwitch [data-profile="main"]')?.click() },
  { group: "快捷操作", id: "act-demo", title: "切换至「离线演示库」", sub: "无需网络与 API Key，体验完整沙盒流程", icon: "cpu", keywords: "demo smoke offline 离线 演示", action: () => document.querySelector('#sourceSwitch [data-profile="demo"]')?.click() },
];

function navigate(hash) {
  if (window.location.hash !== hash) {
    window.location.hash = hash;
  }
}

/* ------------------------------------------------ 1. Sidebar ambient glow */
function initSidebarGlow() {
  const sidebar = document.getElementById("sidebar");
  if (!sidebar || REDUCED_MOTION) return;
  sidebar.addEventListener("pointermove", (e) => {
    const rect = sidebar.getBoundingClientRect();
    sidebar.style.setProperty("--sx", `${e.clientX - rect.left}px`);
    sidebar.style.setProperty("--sy", `${e.clientY - rect.top}px`);
    sidebar.style.setProperty("--s-alpha", "1");
  });
  sidebar.addEventListener("pointerleave", () => {
    sidebar.style.setProperty("--s-alpha", "0");
  });
}

/* ------------------------------------------- 2. Hero 3D orbit & spotlight */
function enhanceHero(root) {
  const hero = root.querySelector(".hero");
  if (!hero || hero.dataset.fxHero || REDUCED_MOTION) return;
  hero.dataset.fxHero = "1";

  hero.addEventListener("pointermove", (e) => {
    const rect = hero.getBoundingClientRect();
    const relX = e.clientX - rect.left;
    const relY = e.clientY - rect.top;
    const nx = (relX / rect.width - 0.5) * 2;
    const ny = (relY / rect.height - 0.5) * 2;
    hero.style.setProperty("--hx", `${relX}px`);
    hero.style.setProperty("--hy", `${relY}px`);
    hero.style.setProperty("--h-alpha", "1");
    hero.style.setProperty("--tilt-x", `${(-ny * 8).toFixed(2)}deg`);
    hero.style.setProperty("--tilt-y", `${(nx * 10).toFixed(2)}deg`);
    hero.style.setProperty("--px", `${(nx * 14).toFixed(1)}px`);
    hero.style.setProperty("--py", `${(ny * 12).toFixed(1)}px`);
  });

  hero.addEventListener("pointerleave", () => {
    hero.style.setProperty("--h-alpha", "0");
    hero.style.setProperty("--tilt-x", "0deg");
    hero.style.setProperty("--tilt-y", "0deg");
    hero.style.setProperty("--px", "0px");
    hero.style.setProperty("--py", "0px");
  });
}

/* --------------------------------- 3. Tactile spotlight & subtle tilt cards */
const SPOTLIGHT_SELECTOR =
  ".stat-card, .report-spotlight, .example-prompt, .route-card, .metric-card, .version-row";
const TILT_SELECTOR = ".stat-card, .example-prompt, .route-card, .metric-card";

function enhanceCards(root) {
  if (REDUCED_MOTION) return;
  root.querySelectorAll(SPOTLIGHT_SELECTOR).forEach((card) => {
    if (card.dataset.fxCard) return;
    card.dataset.fxCard = "1";
    card.classList.add("fx-spotlight");
    const allowTilt = card.matches(TILT_SELECTOR);
    if (allowTilt) card.classList.add("fx-tilt");

    card.addEventListener("pointermove", (e) => {
      const rect = card.getBoundingClientRect();
      const x = e.clientX - rect.left;
      const y = e.clientY - rect.top;
      card.style.setProperty("--mx", `${x}px`);
      card.style.setProperty("--my", `${y}px`);
      card.style.setProperty("--m-alpha", "1");
      if (allowTilt && rect.width > 0 && rect.height > 0) {
        const nx = x / rect.width - 0.5;
        const ny = y / rect.height - 0.5;
        card.style.setProperty("--rx", `${(-ny * 5).toFixed(2)}deg`);
        card.style.setProperty("--ry", `${(nx * 5).toFixed(2)}deg`);
      }
    });

    card.addEventListener("pointerleave", () => {
      card.style.setProperty("--m-alpha", "0");
      if (allowTilt) {
        card.style.setProperty("--rx", "0deg");
        card.style.setProperty("--ry", "0deg");
      }
    });
  });
}

/* -------------------------------------------- 4. Magnetic CTA buttons */
function enhanceMagneticButtons(root) {
  if (REDUCED_MOTION) return;
  root.querySelectorAll(".btn-lime, .btn-primary").forEach((btn) => {
    if (btn.dataset.fxMag) return;
    btn.dataset.fxMag = "1";
    btn.classList.add("btn-magnetic");

    btn.addEventListener("pointermove", (e) => {
      if (btn.disabled) return;
      const rect = btn.getBoundingClientRect();
      const dx = ((e.clientX - rect.left) / rect.width - 0.5) * 8;
      const dy = ((e.clientY - rect.top) / rect.height - 0.5) * 6;
      btn.style.setProperty("--mag-x", `${dx.toFixed(1)}px`);
      btn.style.setProperty("--mag-y", `${dy.toFixed(1)}px`);
    });

    btn.addEventListener("pointerleave", () => {
      btn.style.setProperty("--mag-x", "0px");
      btn.style.setProperty("--mag-y", "0px");
    });
  });
}

/* ----------------------------------- 5. Interactive allocation bar morph */
let allocTooltipEl = null;

function ensureAllocTooltip() {
  if (allocTooltipEl) return allocTooltipEl;
  allocTooltipEl = document.createElement("div");
  allocTooltipEl.className = "alloc-tooltip";
  allocTooltipEl.setAttribute("aria-hidden", "true");
  document.body.appendChild(allocTooltipEl);
  return allocTooltipEl;
}

function enhanceAllocationBars(root) {
  root.querySelectorAll(".alloc-bar").forEach((bar) => {
    if (bar.dataset.fxAlloc) return;
    bar.dataset.fxAlloc = "1";
    const segs = Array.from(bar.querySelectorAll(".alloc-seg"));
    if (!segs.length) return;
    const tip = ensureAllocTooltip();

    segs.forEach((seg) => {
      seg.addEventListener("pointerenter", (e) => {
        bar.classList.add("has-hover");
        segs.forEach((s) => s.classList.toggle("is-active", s === seg));
        const label = seg.dataset.label || seg.getAttribute("title") || "";
        const weight = seg.dataset.weight || "";
        if (label) {
          tip.innerHTML = `<span>${escapeHtml(label)}</span>${weight ? `<strong>${escapeHtml(weight)}</strong>` : ""}`;
          positionAllocTip(tip, e);
          tip.classList.add("is-visible");
        }
      });
      seg.addEventListener("pointermove", (e) => {
        positionAllocTip(tip, e);
      });
    });

    bar.addEventListener("pointerleave", () => {
      bar.classList.remove("has-hover");
      segs.forEach((s) => s.classList.remove("is-active"));
      tip.classList.remove("is-visible");
    });
  });
}

function positionAllocTip(tip, event) {
  tip.style.left = `${event.clientX}px`;
  tip.style.top = `${event.clientY}px`;
}

/* --------------------------- 6. Interactive SVG line chart crosshair & tip */
function enhanceLineCharts(root) {
  root.querySelectorAll(".chart-wrap").forEach((wrap) => {
    if (wrap.dataset.fxChart) return;
    wrap.dataset.fxChart = "1";
    const svg = wrap.querySelector("svg.line-chart");
    const tip = wrap.querySelector(".chart-tooltip");
    const crosshair = wrap.querySelector(".chart-crosshair");
    if (!svg || !tip) return;
    const points = Array.from(svg.querySelectorAll(".chart-point"));
    if (!points.length) return;

    const activateIndex = (idx) => {
      points.forEach((pt, i) => {
        const active = i === idx;
        pt.classList.toggle("is-active", active);
        pt.setAttribute("r", active ? "5.2" : "3");
      });
      const pt = points[idx];
      const cx = Number(pt.getAttribute("cx"));
      const cy = Number(pt.getAttribute("cy"));
      if (crosshair) {
        crosshair.setAttribute("x1", String(cx));
        crosshair.setAttribute("x2", String(cx));
        crosshair.classList.add("is-visible");
      }
      const vb = svg.viewBox.baseVal;
      const svgRect = svg.getBoundingClientRect();
      const wrapRect = wrap.getBoundingClientRect();
      const px = (cx / vb.width) * svgRect.width + (svgRect.left - wrapRect.left);
      const py = (cy / vb.height) * svgRect.height + (svgRect.top - wrapRect.top);
      tip.innerHTML = `<span class="ct-label">${escapeHtml(pt.dataset.label || "")}</span><span class="ct-val">${escapeHtml(pt.dataset.val || "")}</span>`;
      const clampedX = Math.max(54, Math.min(wrapRect.width - 54, px));
      tip.style.left = `${clampedX}px`;
      tip.style.top = `${Math.max(40, py)}px`;
      tip.classList.add("is-visible");
    };

    svg.addEventListener("pointermove", (e) => {
      const vb = svg.viewBox.baseVal;
      const rect = svg.getBoundingClientRect();
      if (!rect.width || !vb.width) return;
      const mouseX = ((e.clientX - rect.left) / rect.width) * vb.width;
      let bestIdx = 0;
      let bestDist = Infinity;
      points.forEach((pt, i) => {
        const dist = Math.abs(Number(pt.getAttribute("cx")) - mouseX);
        if (dist < bestDist) {
          bestDist = dist;
          bestIdx = i;
        }
      });
      activateIndex(bestIdx);
    });

    svg.addEventListener("pointerleave", () => {
      points.forEach((pt) => {
        pt.classList.remove("is-active");
        pt.setAttribute("r", "3");
      });
      if (crosshair) crosshair.classList.remove("is-visible");
      tip.classList.remove("is-visible");
    });
  });
}

/* -------------------------------------- 7. Range slider dynamic track fill */
function enhanceRangeInputs(root) {
  root.querySelectorAll('input[type="range"]').forEach((input) => {
    const sync = () => {
      const min = Number(input.min || 0);
      const max = Number(input.max || 100);
      const val = Number(input.value || 0);
      const pct = max > min ? ((val - min) / (max - min)) * 100 : 0;
      input.style.setProperty("--range-pct", `${pct.toFixed(2)}%`);
    };
    sync();
    if (!input.dataset.fxRange) {
      input.dataset.fxRange = "1";
      input.addEventListener("input", sync);
    }
  });
}

/* -------------------------------------- 8. Smooth dashboard stat count-up */
function animateStatNumbers(root) {
  if (REDUCED_MOTION) return;
  root.querySelectorAll(".stat-card .stat-value").forEach((el) => {
    if (el.dataset.fxCounted) return;
    const raw = (el.textContent || "").trim();
    if (!/^\d+$/.test(raw)) return;
    const target = Number(raw);
    el.dataset.fxCounted = "1";
    if (target <= 0 || target > 100000) return;
    const duration = Math.min(560, 240 + target * 14);
    const start = performance.now();
    const tick = (now) => {
      const t = Math.min(1, (now - start) / duration);
      const eased = 1 - Math.pow(1 - t, 3);
      el.textContent = String(Math.round(target * eased));
      if (t < 1) requestAnimationFrame(tick);
      else el.textContent = String(target);
    };
    requestAnimationFrame(tick);
  });
}

/* -------------------------------------- 9. Command Palette (Ctrl+K / ⌘K) */
const cmdState = {
  open: false,
  query: "",
  selectedIndex: 0,
  filtered: COMMANDS,
};

function renderCmdList() {
  const list = document.getElementById("cmdList");
  if (!list) return;
  const q = cmdState.query.trim().toLowerCase();
  const filtered = q
    ? COMMANDS.filter(
        (item) =>
          item.title.toLowerCase().includes(q) ||
          item.sub.toLowerCase().includes(q) ||
          item.keywords.toLowerCase().includes(q),
      )
    : COMMANDS;
  cmdState.filtered = filtered;
  if (cmdState.selectedIndex >= filtered.length) {
    cmdState.selectedIndex = Math.max(0, filtered.length - 1);
  }
  if (!filtered.length) {
    list.innerHTML = `<div class="cmd-empty">没有匹配「${escapeHtml(cmdState.query)}」的页面或操作</div>`;
    return;
  }
  let html = "";
  let lastGroup = "";
  filtered.forEach((item, idx) => {
    if (item.group !== lastGroup) {
      lastGroup = item.group;
      html += `<div class="cmd-group-title">${escapeHtml(item.group)}</div>`;
    }
    html += `<button type="button" class="cmd-item${idx === cmdState.selectedIndex ? " is-selected" : ""}" data-cmd-idx="${idx}">
      <span class="cmd-item-left">
        <span class="cmd-item-icon">${icon(item.icon, 15)}</span>
        <span>
          <span class="cmd-item-title">${escapeHtml(item.title)}</span>
          <span class="cmd-item-sub">${escapeHtml(item.sub)}</span>
        </span>
      </span>
      <span class="cmd-item-hint">↵</span>
    </button>`;
  });
  list.innerHTML = html;
}

function openCommandPalette() {
  const layer = document.getElementById("cmdLayer");
  const input = document.getElementById("cmdInput");
  if (!layer || !input) return;
  cmdState.open = true;
  cmdState.query = "";
  cmdState.selectedIndex = 0;
  input.value = "";
  renderCmdList();
  layer.hidden = false;
  requestAnimationFrame(() => layer.classList.add("is-open"));
  window.setTimeout(() => input.focus(), 20);
}

function closeCommandPalette() {
  const layer = document.getElementById("cmdLayer");
  if (!layer || layer.hidden) return;
  cmdState.open = false;
  layer.classList.remove("is-open");
  window.setTimeout(() => {
    if (!cmdState.open) layer.hidden = true;
  }, 180);
}

function runSelectedCommand(idx = cmdState.selectedIndex) {
  const item = cmdState.filtered[idx];
  if (!item) return;
  closeCommandPalette();
  item.action();
}

function initCommandPalette() {
  const trigger = document.getElementById("cmdTrigger");
  const triggerIcon = document.getElementById("cmdTriggerIcon");
  const searchIcon = document.getElementById("cmdSearchIcon");
  const layer = document.getElementById("cmdLayer");
  const input = document.getElementById("cmdInput");
  const list = document.getElementById("cmdList");

  if (triggerIcon) triggerIcon.innerHTML = icon("search", 14);
  if (searchIcon) searchIcon.innerHTML = icon("search", 17);

  trigger?.addEventListener("click", openCommandPalette);

  layer?.addEventListener("click", (e) => {
    if (e.target.closest("[data-cmd-backdrop]")) {
      closeCommandPalette();
      return;
    }
    const btn = e.target.closest("[data-cmd-idx]");
    if (btn) {
      runSelectedCommand(Number(btn.dataset.cmdIdx));
    }
  });

  list?.addEventListener("pointermove", (e) => {
    const btn = e.target.closest("[data-cmd-idx]");
    if (!btn) return;
    const idx = Number(btn.dataset.cmdIdx);
    if (idx !== cmdState.selectedIndex) {
      cmdState.selectedIndex = idx;
      list.querySelectorAll(".cmd-item").forEach((el, i) => {
        el.classList.toggle("is-selected", i === idx);
      });
    }
  });

  input?.addEventListener("input", () => {
    cmdState.query = input.value;
    cmdState.selectedIndex = 0;
    renderCmdList();
  });

  document.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
      e.preventDefault();
      if (cmdState.open) closeCommandPalette();
      else openCommandPalette();
      return;
    }
    if (!cmdState.open) return;
    if (e.key === "Escape") {
      e.preventDefault();
      closeCommandPalette();
    } else if (e.key === "ArrowDown") {
      e.preventDefault();
      if (cmdState.filtered.length) {
        cmdState.selectedIndex = (cmdState.selectedIndex + 1) % cmdState.filtered.length;
        renderCmdList();
      }
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      if (cmdState.filtered.length) {
        cmdState.selectedIndex =
          (cmdState.selectedIndex - 1 + cmdState.filtered.length) % cmdState.filtered.length;
        renderCmdList();
      }
    } else if (e.key === "Enter") {
      e.preventDefault();
      runSelectedCommand();
    }
  });
}

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function enhanceView() {
  const root = document.getElementById("view");
  if (!root) return;
  enhanceHero(root);
  enhanceCards(root);
  enhanceMagneticButtons(root);
  enhanceAllocationBars(root);
  enhanceLineCharts(root);
  enhanceRangeInputs(root);
  animateStatNumbers(root);
}

function boot() {
  initSidebarGlow();
  initCommandPalette();
  enhanceView();

  const viewEl = document.getElementById("view");
  if (viewEl && typeof MutationObserver !== "undefined") {
    let rafId = 0;
    const observer = new MutationObserver(() => {
      if (rafId) cancelAnimationFrame(rafId);
      rafId = requestAnimationFrame(() => {
        rafId = 0;
        enhanceView();
      });
    });
    observer.observe(viewEl, { childList: true, subtree: true });
  }
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", boot, { once: true });
} else {
  boot();
}
