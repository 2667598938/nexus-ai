# 架构设计

## 分层

```
浏览器 (Vue3 工作台)
   │  HTTP + SSE
FastAPI (api.py)
   ├── engine.py      编排：会议室 → 决策 → 拆解 → 执行 → 审查 → 返工
   ├── agents.py      角色、四层上下文、预算预留/结算
   ├── gateway.py     四类协议适配、成本计算、重试、降级
   ├── tools.py       文件/命令/Git（受控）
   └── db.py          SQLite（13 表）
        └── workspace/<project_id>/   真实项目文件
```

模块化单体：一个进程，一个数据库，一个工作区根目录。没有消息队列、没有微服务、没有 Redis。理由是首版的目标是"链路闭合且可审计"，不是水平扩展。

## 一次完整运行

```
用户点「启动」
  └─ run_project(pid)
       ├─ 无任务 → meeting_and_plan
       │     ├─ 独立立场：pm/arch/test/reviewer 并行调用，互不可见
       │     ├─ 交叉质疑：每人看到他人立场，必须点名反驳
       │     ├─ 负责人裁决：输出采纳/否决/约束/验收标准 → Decision(frozen)
       │     └─ 负责人拆解：JSON 任务列表 → Task(PENDING/READY, deps 转 id)
       └─ while 循环
             ├─ _guard：急停 > 暂停 > 预算 → 决定 stop / go
             ├─ _pick_task：READY 或 PENDING 且依赖全 COMPLETED，按 priority
             ├─ execute_task
             │     ├─ dev：产出 JSON files → 写盘 → 记 Artifact 版本
             │     ├─ test：给出命令 → 受限执行 → 记 ToolCall(退出码/stdout)
             │     ├─ reviewer：带文件内容 + 测试结果 → PASS/FAIL
             │     ├─ PASS → COMPLETED + git commit
             │     └─ FAIL → REWORK（attempts+1）；超上限 → FAILED + 审批单
             └─ 全部 COMPLETED → project.completed
```

## 任务状态机

```
PENDING ──依赖满足──> READY ──被调度──> RUNNING
                                  ├─ PASS ─────> COMPLETED
                                  ├─ FAIL ─────> REWWORK ──重置──> READY
                                  ├─ 超重试 ───> FAILED      (项目 blocked, 生成审批)
                                  ├─ 预算不足 ─> BLOCKED     (项目 blocked)
                                  └─ 急停 ─────> CANCELLED
```

`WAITING_APPROVAL`、`IN_REVIEW` 在当前实现中作为保留状态：审查在主流程内同步完成，不单独停留；人工审批通过 `Approval.status` 表达。

## 预算模型

```
调用前：ceiling = estimate_tokens(prompt) * 价格_in + max_tokens * 价格_out
        spent + reserved + ceiling <= budget ？ 否则 BudgetExceeded
        reserved += ceiling
调用后：reserved -= ceiling; spent += actual
```

并发场景下先批量 reserve 再并发请求，避免多个请求同时吃掉同一份余额。急停/取消时强制 `reserved = 0`，防止残留。

## 崩溃恢复

- 每个任务开始前写 `Checkpoint`
- 进程启动时 `recover_on_boot()`：所有 `RUNNING` → `READY`，所有 `running` 项目 → `paused`
- `COMPLETED` 任务不再进入调度（`_pick_task` 只选 READY/PENDING）
- 幂等边界：文件写入会覆盖同名文件并生成新 Artifact 版本，不产生重复任务记录

## 上下文管理

四层折算为一次组装：

| 层 | 来源 | 作用 |
|---|---|---|
| 私有 | 当前会话最近消息（按预算由新到旧裁剪） | 让角色知道刚才吵了什么 |
| 团队 | 项目 brief + constraints + 已冻结 Decision | 保证所有人对目标一致 |
| 项目 | MemoryEntry（关键词召回 top 5，pinned 加权） | 长期事实不丢 |
| 任务 | 当前 task 的 goal / acceptance / 上次审查意见 | 保证这次交付对得上验收 |

总长度限制 9000 字符。超限时先砍私有上下文，保留团队与任务约束——这是有意的取舍：目标与验收不能丢，闲聊可以丢。

## 为什么不用 LangGraph

本项目需要的不是任意图，而是四件事：状态落库、依赖判定、预算闸门、崩溃恢复。这四件事都必须跟自己的表结构绑定。引入 LangGraph 会得到一套并行于数据库的状态机，恢复时两个真相源要对齐，成本高于收益。当出现"条件分支 + 循环 + 人工中断点"的复杂工作流时再评估。

## 扩展点（已预留）

- `Provider.capabilities`：模型能力注册表，决定是否允许工具调用/视觉/长上下文
- `tools.py` 的 `run_command`：把 `subprocess` 换成 Docker exec 即可升级为容器隔离
- `agents.recall_memory`：把关键词召回换成向量召回即可接 pgvector
- `Task.deps`：改为并行调度只需把 `_pick_task` 一次取多个无冲突任务
