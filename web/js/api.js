export class ApiError extends Error {
  constructor(message, status = 0) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

function withQuery(path, params = {}) {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== null && value !== "") {
      query.set(key, String(value));
    }
  }
  const suffix = query.toString();
  return suffix ? `${path}?${suffix}` : path;
}

async function request(path, options = {}) {
  let response;
  try {
    response = await fetch(path, {
      cache: "no-store",
      ...options,
      headers: {
        Accept: "application/json",
        ...(options.body ? { "Content-Type": "application/json" } : {}),
        ...(options.headers || {}),
      },
    });
  } catch (error) {
    throw new ApiError("无法连接本地服务，请确认 `fund-shadow web` 仍在运行。", 0);
  }
  let payload = null;
  const text = await response.text();
  try {
    payload = text ? JSON.parse(text) : {};
  } catch {
    payload = {};
  }
  if (!response.ok) {
    throw new ApiError(payload?.error || `请求失败（HTTP ${response.status}）`, response.status);
  }
  return payload;
}

export function apiGet(resource, params = {}) {
  return request(`/api/${resource}${withQuery("", params)}`);
}

export const api = {
  health: () => apiGet("health"),
  overview: (profile) => apiGet("overview", { profile }),
  runs: (profile) => apiGet("runs", { profile }),
  run: (profile, runId) => apiGet(`runs/${encodeURIComponent(runId)}`, { profile }),
  versions: (profile) => apiGet("versions", { profile }),
  version: (profile, versionId) =>
    apiGet(`versions/${encodeURIComponent(versionId)}`, { profile }),
  reports: (profile) => apiGet("reports", { profile }),
  report: (profile, reportId) =>
    apiGet(`reports/${encodeURIComponent(reportId)}`, { profile }),
  reportVisualization: (profile, reportId, benchmark = "") =>
    apiGet(`reports/${encodeURIComponent(reportId)}/visualization`, { profile, benchmark }),
  audits: (profile, runId = "") => apiGet("audits", { profile, run_id: runId }),
  audit: (profile, auditId) =>
    apiGet(`audits/${encodeURIComponent(auditId)}`, { profile }),
  monitors: (profile, versionId = "") =>
    apiGet("monitors", { profile, version_id: versionId }),
  jobs: (profile) => apiGet("jobs", { profile }),
  job: (jobId) => apiGet(`jobs/${encodeURIComponent(jobId)}`),
  startJob: (payload) =>
    request("/api/jobs", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  cancelJob: (jobId) =>
    request(`/api/jobs/${encodeURIComponent(jobId)}/cancel`, {
      method: "POST",
    }),
  deleteRun: (profile, runId) =>
    request(`/api/runs/${encodeURIComponent(runId)}${withQuery("", { profile })}`, {
      method: "DELETE",
    }),
  deleteReport: (profile, reportId) =>
    request(`/api/reports/${encodeURIComponent(reportId)}${withQuery("", { profile })}`, {
      method: "DELETE",
    }),
  deleteVersion: (profile, versionId) =>
    request(`/api/versions/${encodeURIComponent(versionId)}${withQuery("", { profile })}`, {
      method: "DELETE",
    }),
};

export function reportAssetUrl(profile, reportId, name) {
  return withQuery("/api/report-asset", { profile, report_id: reportId, name });
}
