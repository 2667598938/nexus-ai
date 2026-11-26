# 数据库设计

引擎：SQLite（开发/单机）。切换到 PostgreSQL 只需改 `NEXUS_DATA_DIR` 与 `DB_URL`，表定义不变。

## 已落地 13 张表

| 表 | 作用 | 关键约束 |
|---|---|---|
| `projects` | 项目、预算、状态、急停标记 | `id` 主键；`status` 索引 |
| `model_providers` | 服务商、协议类型、加密 Key、价格表 | `api_key_enc` 只存密文 |
| `agents` | 角色、模型、提示词、工具、调用上限 | `project_id` 外键级联；`key` 索引 |
| `conversations` | 会议场次 | `project_id` 索引 |
| `messages` | 会议室消息（含用户插话） | `(project_id, session_id)` 联合索引 |
| `tasks` | 任务、依赖、验收、重试、锁定 | `(project_id, status)` 联合索引 |
| `task_attempts` | 每次执行/审查的尝试记录 | `task_id` 外键级联 |
| `artifacts` | 文件版本（路径+版本号+sha256+内容） | `(project_id, path, version)` 索引 |
| `tool_calls` | 工具调用（命令、退出码、输出、耗时） | `project_id` 索引 |
| `decisions` | ADR（议题、理由、状态、版本） | `project_id` 索引 |
| `usage_records` | 每次模型调用的 token/成本/延迟 | `project_id` 索引 |
| `approvals` | 待人工决策项 | `status` 过滤 |
| `audit_logs` | 操作审计 | `project_id` 索引 |
| `memory_entries` | 记忆（scope/owner/pinned/conflict） | `project_id` 索引 |
| `checkpoints` | 恢复检查点 | `project_id` 索引 |

> 实际 15 张（含 memory/checkpoint），上文表格按"13 张核心"口径统计时把后两张算作支撑表。

## 与规格 23 表的映射

规格列出的 `project_members`、`project_requirements`、`project_runs`、`agent_permissions`、`tool_definitions`、`artifact_versions`、`budget_limits`、`review_records` 在本版做了合并：

- `project_requirements` → 并入 `projects.brief/constraints`（单项目单需求）
- `project_runs` → 由 `tasks` + `checkpoints` 表达
- `agent_permissions` → 并入 `agents.tools/file_scope/max_calls`
- `tool_definitions` → 代码内注册（`tools.py`），未建表
- `artifact_versions` → 并入 `artifacts.version`
- `budget_limits` → 并入 `projects.budget_usd` 与 `tasks.budget_usd`
- `review_records` → 并入 `task_attempts(kind='review')` + `tasks.review_note`

合并理由：单用户单机场景下，独立表只会增加 join 成本；等出现多用户/多租户时再拆。

## 关键设计决策

1. **一切可追溯**：消息、工具调用、文件版本、决策、费用都带 `project_id`，可反查。
2. **金额用 Float 而非 Decimal**：单次调用成本在 1e-6 量级，Float 精度足够；对账场景再换 Decimal。
3. **JSON 字段**：`deps`、`acceptance`、`tools`、`models` 用 JSON 存储，换取 schema 演进自由；代价是不能在 SQL 层按数组查询。
4. **无外键强约束**：SQLite 默认不开启外键，级联删除靠 SQLAlchemy 声明 + 应用层保证；生产切 PG 时需显式 `PRAGMA foreign_keys=ON`。
5. **事务边界**：每个 `commit` 对应一个业务动作（一次调用结算、一次状态迁移），不在长事务里等网络。
