const BASE = "/api";

async function req(path, opts = {}) {
  const r = await fetch(BASE + path, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  if (!r.ok) {
    let msg = r.statusText;
    try { msg = (await r.text()).slice(0, 200); } catch (e) { /* ignore */ }
    throw new Error(msg);
  }
  return r.json();
}

export const api = {
  projects: () => req("/projects"),
  detail: (id) => req(`/projects/${id}`),
  create: (b) => req("/projects", { method: "POST", body: JSON.stringify(b) }),
  start: (id) => req(`/projects/${id}/start`, { method: "POST" }),
  pause: (id) => req(`/projects/${id}/pause`, { method: "POST" }),
  resume: (id) => req(`/projects/${id}/resume`, { method: "POST" }),
  stop: (id) => req(`/projects/${id}/stop`, { method: "POST" }),
  unlock: (id) => req(`/projects/${id}/unlock`, { method: "POST" }),
  say: (id, content, clientMessageId = "", quoteOf = "", supersede = false) =>
    req(`/projects/${id}/say`, {
      method: "POST",
      body: JSON.stringify({
        content, client_message_id: clientMessageId, quote_of: quoteOf, supersede,
      }),
    }),
  deliveries: (id, state = "") => req(`/projects/${id}/deliveries${state ? `?state=${state}` : ""}`),
  requeueDelivery: (id, did) =>
    req(`/projects/${id}/deliveries/${did}/requeue`, { method: "POST" }),
  calls: (id, state = "") => req(`/projects/${id}/calls${state ? `?state=${state}` : ""}`),
  call: (cid) => req(`/calls/${cid}`),
  budget: (id) => req(`/projects/${id}/budget`),
  files: (id) => req(`/projects/${id}/files`),
  file: (id, path) => req(`/projects/${id}/file?path=${encodeURIComponent(path)}`),
  toolcalls: (id) => req(`/projects/${id}/toolcalls`),
  selfcheck: (id) => req(`/projects/${id}/selfcheck`, { method: "POST" }),
  // v0.6 能力注册中心与动态团队
  caps: () => req("/registry/capabilities"),
  roles: (kind = "") => req("/registry/roles" + (kind ? `?kind=${kind}` : "")),
  teamPreview: (id, kind = "") =>
    req(`/projects/${id}/team/preview${kind ? "?kind=" + kind : ""}`, { method: "POST" }),
  teamPlan: (b) => req("/team/plan", { method: "POST", body: JSON.stringify(b) }),
  addAgent: (id, b) => req(`/projects/${id}/agents`, { method: "POST", body: JSON.stringify(b) }),
  removeAgent: (id, aid) => req(`/projects/${id}/agents/${aid}`, { method: "DELETE" }),
  setCapability: (id, aid, level, reason = "") =>
    req(`/projects/${id}/agents/${aid}/capability`, {
      method: "POST", body: JSON.stringify({ level, reason }),
    }),
  // v0.6 交付中心
  delivery: (id) => req(`/projects/${id}/delivery`),
  deliveryDoc: (id) => req(`/projects/${id}/delivery/preview`),
  exportZip: (id) => req(`/projects/${id}/export`, { method: "POST" }),
  exports: (id) => req(`/projects/${id}/exports`),
  audit: (id) => req(`/projects/${id}/audit`),
  usage: (id) => req(`/projects/${id}/usage`),
  approvals: () => req("/approvals"),
  decide: (id, approved, note = "") =>
    req(`/approvals/${id}/decide`, { method: "POST", body: JSON.stringify({ approved, note }) }),
  providers: () => req("/providers"),
  createProvider: (b) => req("/providers", { method: "POST", body: JSON.stringify(b) }),
  patchProvider: (id, b) => req(`/providers/${id}`, { method: "PATCH", body: JSON.stringify(b) }),
  deleteProvider: (id) => req(`/providers/${id}`, { method: "DELETE" }),
  testProvider: (id, model = "") =>
    req(`/providers/${id}/test`, { method: "POST", body: JSON.stringify({ model }) }),
  discoverModels: (id) => req(`/providers/${id}/models`),
  saveTeam: (id, assignments) =>
    req(`/projects/${id}/team`, { method: "PUT", body: JSON.stringify({ assignments }) }),
  retryTask: (pid, taskId, reason = "") =>
    req(`/projects/${pid}/tasks/${taskId}/retry`, { method: "POST", body: JSON.stringify({ reason }) }),
  costs: (id) => req(`/projects/${id}/costs`),
  dag: (id) => req(`/projects/${id}/dag`),
  traces: (id) => req(`/projects/${id}/traces`),
  versions: (id, path) => req(`/projects/${id}/versions?path=${encodeURIComponent(path)}`),
  diff: (id, path, vfrom = 0, vto = 0) =>
    req(`/projects/${id}/diff?path=${encodeURIComponent(path)}&vfrom=${vfrom}&vto=${vto}`),
  meta: () => req("/meta"),
};
