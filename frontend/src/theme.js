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

// 界面上不显示"H 岚""陈砚"这类人名 —— 对使用者没有信息量。
// 主标识一律用职责：产品经理、开发工程师、独立质量审查员……
export const ROLE_LABEL = {
  lead: "项目主控",
  pm: "产品经理",
  arch: "技术架构师",
  dev: "开发工程师",
  test: "测试工程师",
  reviewer: "独立质量审查员",
};

const ROLE_CHAR = { lead: "控", pm: "产", arch: "架", dev: "开", test: "测", reviewer: "审" };

const ROLE_SHORT = { lead: "主控", pm: "产品", arch: "架构", dev: "开发", test: "测试", reviewer: "审查" };

export function agentRole(agent) {
  if (!agent) return "成员";
  return ROLE_LABEL[agent.key] || agent.role || agent.name || "成员";
}

export function agentShort(agent) {
  if (!agent) return "成员";
  return ROLE_SHORT[agent.key] || agentRole(agent);
}

export function roleChar(agent) {
  if (!agent) return "?";
  return ROLE_CHAR[agent.key] || (agentRole(agent) || "?")[0];
}
