/*
 * Opened web/index.html directly from disk (file://)?
 * A browser cannot load ES modules over file:// or call the local API, so the
 * normal app cannot boot. Show a clear, styled explanation instead of leaving
 * a naked HTML skeleton on screen. Over http:// this script does nothing.
 */
(function () {
  "use strict";

  if (window.location.protocol !== "file:") return;

  function render() {
    document.documentElement.classList.add("file-protocol");
    const brandMark = document.getElementById("brandMark");
    if (brandMark) {
      brandMark.innerHTML =
        '<svg class="brand-glyph" width="42" height="42" viewBox="0 0 48 48" fill="none" aria-hidden="true">' +
        '<rect x="1" y="1" width="46" height="46" rx="14" fill="#c9df79"/>' +
        '<path d="M8 29c4.2-9 9.6-13.5 16-13.5S36 20 40 29" stroke="#10251f" stroke-width="2.6" stroke-linecap="round"/>' +
        '<path d="M12 34c3.2-5.2 7.2-7.8 12-7.8s8.8 2.6 12 7.8" stroke="#10251f" stroke-width="2.2" stroke-linecap="round" opacity=".55"/>' +
        '<circle cx="24" cy="15.5" r="4.2" fill="#10251f"/>' +
        "</svg>";
    }
    const crumbs = document.getElementById("crumbs");
    if (crumbs) {
      crumbs.innerHTML = '<span class="crumb-current">本地文件打开指引</span>';
    }
    const view = document.getElementById("view");
    if (!view) return;
    view.innerHTML = `
      <div class="page">
        <header class="page-head">
          <div>
            <div class="page-kicker">LOCAL SERVICE REQUIRED</div>
            <h1>请通过本地服务打开工作台</h1>
            <p class="page-desc">
              当前是以文件方式直接打开 <code>web/index.html</code>。浏览器在这种模式下无法加载 ES Module、调用
              <code>/api/*</code> 接口或读取本地 SQLite，所以页面只剩下未完成的骨架。这不是前端设计简化：
              通过下方的本地服务地址访问即可看到完整工作台。
            </p>
          </div>
        </header>
        <div class="file-guard-grid">
          <section class="card card-pad file-guard-card">
            <div class="eyebrow">STEP 1</div>
            <h2 class="file-guard-title">启动本地 Web 服务</h2>
            <p class="card-sub">在项目根目录打开 PowerShell，执行：</p>
            <div class="cli-box">
              <div class="cli-box-head"><span>PowerShell</span><span class="small muted">项目根目录</span></div>
              <pre class="cli-command">powershell -NoProfile -ExecutionPolicy Bypass -File ./scripts/start-web.ps1</pre>
            </div>
            <p class="small muted file-guard-hint">
              也可以运行 <code>fund-shadow web</code> 或 <code>python -m fund_shadow web</code>。
              脚本在前台运行，按 <code>Ctrl+C</code> 停止；停止服务不会删除 SQLite 中的研究数据。
            </p>
          </section>
          <section class="card card-pad file-guard-card">
            <div class="eyebrow">STEP 2</div>
            <h2 class="file-guard-title">在浏览器打开服务地址</h2>
            <p class="card-sub">
              默认地址是 <code>http://127.0.0.1:8765/</code>；如果服务已经启动，可以直接打开：
            </p>
            <div class="file-guard-actions">
              <a class="btn btn-primary btn-lg" href="http://127.0.0.1:8765/">打开本地工作台</a>
            </div>
            <div class="callout callout-info file-guard-callout">
              <strong>不要直接双击 <code>web/index.html</code>。</strong>
              工作台依赖本地服务提供的页面、API、任务轮询和 SQLite 数据。
            </div>
          </section>
        </div>
        <div class="callout callout-warning file-guard-callout">
          <strong>服务已在运行但仍无法打开？</strong>
          请查看启动终端中的端口占用或启动报错；也可以用
          <code>./scripts/start-web.ps1 -Port 8770</code> 换一个端口，再访问对应地址。
        </div>
      </div>`;
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", render, { once: true });
  } else {
    render();
  }
})();
