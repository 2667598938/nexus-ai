# 架构设计

## 分层

```
浏览器 (Vue3 工作台 9 视图 + src/algo 手写算法)
   │  HTTP + SSE
FastAPI (api.py)
   ├── engine.py      编排：会议室 → 决策 → 拆解 → DAG 并行执行 → 证据核验 → 仲裁 → 返工
   │     ├── dag.py         环检测 / 最长路径分层 / Kahn 拓扑 / 重心排序
   │     ├── codegen.py     分块续写锚点 / 停滞检测 / 语法门禁
   │     ├── verify.py      审查证据回查（行号 / 引文 / 片段 / 缺失断言）
   │     └── tracing.py     span 树与瀑布聚合（contextvars 维护父子）
   ├── agents.py      角色、四层上下文、原子预算预留/结算
   │     └── retrieval.py   BM25 召回 + 抽取式摘要压缩
   ├── gateway.py     四类协议适配、思考开关、成本计算、重试
   ├── tools.py       文件/命令/Git（白名单准入）
   │     └── winjob.py      Windows Job Object 进程容器
   └── db.py          SQLite（16 表）+ 轻量列迁移
        └── workspace/<project_id>/   真实项目文件
```

模块化单体：一个进程，一个数据库，一个工作区根目录。没有消息队列、没有微服务、没有 Redis。理由是目标是"链路闭合且可审计"，不是水平扩展。

## 一次完整运行

```
用户点「启动」
  └─ run_project(pid)
       ├─ 无任务 → meeting_and_plan
       │     ├─ 独立立场：pm/arch/test/reviewer 并行调用，互不可见（只写自然语言，禁 JSON/命令）
       │     ├─ 交叉质疑：每人看到他人立场，必须点名反驳
       │     ├─ 主控裁决：输出采纳/否决/约束/验收标准 → Decision(frozen)
       │     └─ 主控拆解：JSON 任务列表 → Task(PENDING/READY, deps 转 id, outputs 产出清单)
       │           └─ dag.detect_cycle：有环则断环并写审计，不允许死锁
       └─ while 循环
             ├─ _guard：急停 > 暂停 > 预算 → 决定 stop / go
             ├─ _pick_wave：依赖全 COMPLETED + 文件级写锁不冲突，最多取 3 个
             ├─ asyncio.gather 并行 execute_task（return_exceptions=True，单个失败不拖垮整波）
             │     ├─ dev：分块续写 → 拼接落盘 → 语法门禁（不通过自动定点修复一轮）→ Artifact 版本
             │     ├─ test：给出单条 node/python 命令 → Job Object 内受限执行 → ToolCall(退出码/stdout)
             │     │     └─ 策略拒绝 → 回喂原因重问一次；仍拒绝 → 标"未执行"，不冒充失败证据
             │     ├─ reviewer（必须另一厂商）：带文件内容 + 测试结果 → 逐条 issue 附证据
             │     ├─ verify.ground_review：回查磁盘 → PASS / FAIL / UNVERIFIED
             │     │     └─ UNVERIFIED → 追问一次 → 仍不可核验 → _arbitrate（第三厂商裁决）
             │     ├─ PASS → COMPLETED + git commit
             │     └─ FAIL → REWORK（attempts+1）；超上限 → FAILED + 审批单
             └─ 全部 COMPLETED → project.completed
```

## 任务状态机

```
PENDING ──依赖满足──> READY ──进入波次──> RUNNING
                                  ├─ PASS ─────> COMPLETED
                                  ├─ FAIL ─────> REWORK ──重置──> READY
                                  ├─ 超重试 ───> FAILED      (项目 blocked, 生成审批)
                                  ├─ 预算不足 ─> BLOCKED     (项目 blocked)
                                  └─ 急停 ─────> CANCELLED
```

`WAITING_APPROVAL`、`IN_REVIEW` 是保留状态：审查在主流程内同步完成，不单独停留；人工审批通过 `Approval.status` 表达。

## 并行调度与文件锁

分层用最长路径（`dag.layers`），同层内用重心排序减少连线交叉。调度不是"同层全放"，而是：

1. 依赖必须全部 `COMPLETED`
2. 两个任务的 `outputs` 有交集 → 强制串行（先取优先级高的）
3. 任务未声明 `outputs` → 视为 wild，与任何任务互斥（宁可串行，不赌它不碰别人的文件）
4. 一波最多 `MAX_PARALLEL_TASKS=3`

这是"靠调度避免冲突"，不是"检测到冲突再合并"。没有 worktree、没有三方合并，因此不存在静默覆盖。

## 预算模型（原子）

```
调用前：ceiling = estimate_tokens(prompt) * 价格_in + max_tokens * 价格_out
        UPDATE projects SET reserved = reserved + ceiling
         WHERE id = ? AND spent + reserved + ceiling <= budget
        rowcount = 0 → BudgetExceeded
调用后：reserved = max(0, reserved - ceiling); spent = spent + actual   （同样原子）
```

并行的前提是预算闸门本身原子。早先的"读-判断-写"在 `asyncio.gather` 下会让多个请求同时通过同一份余额校验。急停/取消时强制 `reserved = 0`。

**成本失控留痕**：思考型模型的 reasoning token 可能不受 `max_tokens` 约束（实测方舟 seed-2-1 申请 400 实际输出 7194）。因此网关按厂商显式关思考，且实际输出超申请额度 1.5 倍时写 `cost.overrun` 审计并推事件——天花板失真必须可见，不能只体现在账单上。

## 证据核验与仲裁

审查意见不被直接采信。`verify.verify_issue()` 对每条 issue 的 evidence 做四种回查：

| 证据形式 | 回查方式 |
|---|---|
| `path:line` | 文件存在且该行存在，取回原文 |
| `第N行` | 同上 |
| 反引号引文 | 在指定文件里做连续片段匹配 |
| ≥12 字连续片段 | 全工作区匹配 |
| 缺失类断言（"未实现 X"） | 必须点名真实存在的文件，否则不可核验 |

全部不可核验 → `UNVERIFIED` → 追问一次 → 仍不可核验 → 交仲裁。仲裁者必须与 dev、reviewer **都不同厂商**，裁决落 `Decision` + pinned `MemoryEntry` + `review.arbitrated` 审计。

取舍：测试通过但审查只给 P2/P3 也触发仲裁；测试通过且审查证据不可核验时**放行**。宁可漏掉一个"审查员说不清证据"的缺陷，也不接受"审查员编造行号也能驳回"。这条取舍在评测台里体现为唯一漏检样本 D5。

## 崩溃恢复

- 每个任务开始前写 `Checkpoint`
- 进程启动时 `recover_on_boot()`：所有 `RUNNING` → `READY`，所有 `running` 项目 → `paused`
- `COMPLETED` 任务不再进入调度
- 幂等边界：文件写入覆盖同名文件并生成新 Artifact 版本，不产生重复任务记录
- **测试必须用独立数据目录**（`tests/conftest.py` 设 `NEXUS_DATA_DIR`）。否则一次 pytest 会把正在真实跑的项目按停

## 上下文管理

| 层 | 来源 | 作用 |
|---|---|---|
| 私有 | 当前会话最近消息原文（占 66% 预算） | 让角色知道刚才吵了什么 |
| 私有（压缩） | 更早消息走抽取式摘要 | 不直接丢弃历史结论 |
| 团队 | 项目 brief + constraints + 已冻结 Decision | 保证所有人对目标一致 |
| 项目 | MemoryEntry（BM25 召回 top 5，pinned 加权 1.6） | 长期事实不丢 |
| 任务 | 当前 task 的 goal / acceptance / 上次审查意见 | 保证这次交付对得上验收 |

总长度限制 9000 字符。超限时先压缩私有上下文，保留团队与任务约束。

BM25 用英文词 + 中文二元组分词（无第三方分词依赖），k1=1.5 / b=0.75，IDF 用保证非负的变体。摘要用句频加权 + 位置权重 + 结论词权重 2.5，**先按归一化文本去重再统计词频**——否则模型复读句会把真正重要的句子挤掉（这是实测踩出来的）。

## 可观测性

`spans` 表记录 trace_id / parent_id / kind / name / agent_key / task_id / status / 起止毫秒 / tokens / cost / attrs。父子关系用 `contextvars` 维护：`asyncio` 每个分支自动复制上下文，因此并行任务的 span 天然隔离，不需要手工传 parent。

`GET /projects/{id}/traces` 返回瀑布（相对偏移 + 时长）与按 kind 聚合。前端 `Traces.vue` 画时间轴，标出最慢三次。

## 为什么不用 LangGraph

本项目需要的不是任意图，而是四件事：状态落库、依赖判定、预算闸门、崩溃恢复。这四件事都必须跟自己的表结构绑定。引入 LangGraph 会得到一套并行于数据库的状态机，恢复时两个真相源要对齐，成本高于收益。

## 扩展点（已预留）

- `Provider.capabilities`：模型能力注册表，决定是否允许工具调用/视觉/长上下文
- `tools.run_command`：把 Job Object 换成 Docker exec 即可升级为真容器隔离
- `agents.recall_memory`：BM25 换成向量召回即可接 pgvector（当前有意选词法检索：零依赖、可解释）
- `verify.py`：接入静态分析器可补上"测试通过 + 证据不可核验"的漏检洞