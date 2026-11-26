export const COLORS = {
  lead: "#6366f1",
  pm: "#5b8def",
  arch: "#8b7cf6",
  dev: "#3bae8c",
  test: "#e08a5b",
  reviewer: "#d9534f",
  user: "#c08a3e",
};

export const STATUS_TEXT = {
  PENDING: "等待中",
  READY: "可执行",
  RUNNING: "执行中",
  BLOCKED: "已阻塞",
  WAITING_APPROVAL: "待审批",
  IN_REVIEW: "审查中",
  REWWORK: "返工",
  REWORK: "返工",
  COMPLETED: "已完成",
  FAILED: "失败",
  CANCELLED: "已取消",
};

export const PROJECT_STATUS = {
  draft: "待启动",
  running: "运行中",
  paused: "已暂停",
  blocked: "已阻塞",
  stopped: "已停止",
  completed: "已完成",
};

export function agentColor(agent) {
  if (!agent) return COLORS.user;
  return COLORS[agent.key] || "#666";
}

export function agentFor(agents, id) {
  return (agents || []).find((a) => a.id === id) || null;
}
