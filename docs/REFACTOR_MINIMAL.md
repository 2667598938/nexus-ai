# 最小重构方案

目标：**把调度单位从「任务」换成「事件」**，让多个真实 AI 与用户像专业团队一样自然交流并推进项目。任务流水线降级为团队可以使用的一种工具。

纪律：不新增可视化算法、不新增工程监控页、不扩展固定角色流程、不做竞赛导向堆砌。**复用已有底座，只改调度骨架与交互外壳。**

---

## 一、唯一的核心改动

### 1. 事件表（新增，唯一的调度入口）

新表 `collab_events`：`id / project_id / seq / kind / actor / addressees(JSON) / payload(JSON) / status(pending|handled|dropped) / created_at`。

13 种事件按指令落地：`user_message`、`agent_question`、`agent_reply`、`collab_invite`、`proposal`、`decision_change`、`task_assign`、`tool_run`、`artifact_submit`、`quality_review`、`requirement_change`、`blocked`、`acceptance`。

**所有触发都写事件，包括用户发言、AI 发言、工具结果、任务完成。** 不存在绕过事件的调度路径。

### 2. `/say` 改为真路由（修掉最严重缺陷）

```
POST /say
  → 解析 @（按当前真实团队职责名/简称匹配，支持多个；无 @ 视为对全队）
  → 写 user_message 事件，addressees = 解析结果
  → 唤醒 collab_loop（不再只写记忆就返回）
  → 返回 {event_id, addressees}
```

`Meeting.vue` 的 `mention()` 同时改为携带 `agent_id`，不再靠字符串反查。**@ 未匹配到成员时明确报错，不静默降级。**

### 3. `collab_loop` 取代 `run_project` 的推进逻辑

每轮：取 `pending` 事件 → 决定应答人 → 调模型 → 解析结构化消息 → 派生后续事件 → 落库广播。

应答人选择顺序（**不强制全员发言**）：
1. 事件 `addressees` 显式指定的人；
2. 事件类型对应的职责能力持有者（如 `quality_review` → `review`）；
3. 职责相关性 + 当前未解决问题；
4. 无人相关且无待办 → 不调模型，事件标记 handled，进入 idle。

### 4. 结构化消息协议（AI 之间真交流的基础）

模型返回 JSON：

```json
{
  "say": "公开观点",
  "asks": [{"to": "职责名", "question": "具体问题"}],
  "invite": ["职责名"],
  "proposal": {"topic": "...", "options": [], "rationale": "...", "risk": "..."},
  "decision_change": {"supersedes": "D-003", "reason": "..."},
  "tasks": [{"title": "...", "assignee": "职责名", "outputs": [], "acceptance": []}],
  "needs_tool": {"tool": "...", "args": {}},
  "blocked": {"reason": "...", "missing": "..."}
}
```

引擎据此派生 `agent_question` / `collab_invite` / `proposal` / `decision_change` / `task_assign` / `tool_run` / `blocked` 事件。**被提问的 AI 会在下一轮真的收到问题并调模型回答**，这是场景 B/C 的实现基础。

解析失败时降级为纯发言事件并记审计，**不伪造结构化内容**。

### 5. 任务执行成为工具，结果回流

`task_assign` 事件 → 复用现有 DAG / 文件写锁 / 分块续写 / 语法门禁 / 证据回查 / 仲裁 / 返工。
执行完成 → 写 `artifact_submit` + `quality_review` 事件 → 回到讨论，而不是直接判项目完成。

### 6. 完成后不退出（场景 H）

全部任务完成 → 写 `acceptance` 事件 → `project.status=completed`，但 **loop 转 idle 等待新事件**，不 return。用户继续提问或提下一阶段任务，照常调度。

### 7. 需求变更（场景 D）

`requirement_change` 事件 → 影响分析（比对任务 `goal/outputs/acceptance` 与变更语义）→ 列出受影响任务 → 冻结决策旧版本、写 `decision_change` → 只对受影响任务重规划，已完成且无关的任务不动。

### 8. 自主模式开关（场景 F）

`auto_mode=False` → **只处理用户直接触发的事件**，不自主派生 `task_assign`、不自主推进；交流能力完全保留。

### 9. 终止与护栏（自主 ≠ 无限对话）

沿用并补齐：预算原子扣减与硬上限、`MAX_AUTO_CALLS`、新增 **最大讨论轮次**、**重复检测**（相邻发言高相似即抑制）、**进展检测**（连续 N 轮无新任务/新文件/新决策 → 收敛或提请用户裁决）、**@ 链深度上限**（防两个 AI 互问无限递归）。

任何护栏触发 → 写 `blocked` 事件 + 明确原因 + 保留进度（场景 G）。

---

## 二、前端重构（以自然交流为核心）

| 区域 | 内容 |
| --- | --- |
| 左侧 | 项目与历史会话（不是功能导航） |
| 顶部 | 当前团队成员、运行状态、暂停／继续 |
| 中间 | AI 团队协作消息流 |
| 底部 | 输入框、@成员（真路由）、附件、发送、停止 |
| 右侧 | 可折叠：任务、文件、项目进展、成果、审批 |

消息流四类**视觉区分**：公开讨论 / 工作进展 / 工具调用 / 交付结果。

默认界面**不出现** 完整 JSON、执行命令、堆栈报错、冗长日志。已有折叠与 clamp 机制复用，默认收起。

---

## 三、旧功能保留清单（明确复用，不重写）

| 能力 | 现有实现 | 处置 |
| --- | --- | --- |
| 模型网关、多家厂商、Key 加密 | `gateway.py` / `config.py` | **原样保留** |
| 预算原子扣减、硬上限、急停 | `agents.reserve_budget/settle_budget`、`_guard` | **原样保留**，接入事件护栏 |
| DAG 并行 + 文件写锁 | `dag.py`、`_pick_wave` | **保留为底层能力**，由 `task_assign` 驱动 |
| 分块续写 + 语法门禁 + 未定义引用门禁 | `codegen.py` | **原样保留** |
| 证据回查 + 跨厂商仲裁 | `verify.py`、`_arbitrate` | **原样保留** |
| BM25 上下文工程 | `retrieval.py` | **原样保留** |
| 全链路追踪 | `tracing.py` | 保留，**入口降级** |
| 文件版本与返工差异 | `artifacts` 表、`diff.ts` | 保留，**入口降级** |
| 能力注册 + 动态组建 | `registry.py`、`team.py` | **保留并扩展**：用户自由增删成员、指定模型职责权限；六角色仅作软件模板 |
| 交付清单与真实导出 | `delivery.py`（本轮已验证） | **保留**，作为「成果」抽屉与验收证据 |
| 审批与审计 | `approvals` / `audit_logs` | **原样保留**，护栏触发走审批 |
| Windows Job Object 限制 | `winjob.py` | 保留，**但只能叫缓解，不能叫隔离** |

## 四、降级清单（不删除，移出主入口）

任务看板、任务依赖图、返工差异、调用瀑布、成本明细、模型接入、原始 JSON／命令／堆栈 → **右侧抽屉或高级设置**。默认不占据主界面。

## 五、停止清单（立即停）

- 自研更多可视化算法（Myers／分层／模糊匹配／虚拟滚动已够用）
- 新增工程监控页面
- 继续扩展固定角色流程
- 竞赛答辩导向的技术堆砌
- 以功能页面数量为中心的导航外壳（本轮已撤销）

---

## 六、实施顺序（每阶段跑测试 + 看真实界面 + 更新文档 + 提交）

1. **R1 真 @ 路由**：事件表 + `/say` 解析 + 最小 `collab_loop`（只处理 user_message，能点名回答）。验收 B。
2. **R2 AI 互相提问**：结构化协议 + `agent_question`/`collab_invite` 派生 + 重复与深度护栏。验收 C。
3. **R3 任务成为工具**：`task_assign` 接现有 DAG，结果回流 `artifact_submit`/`quality_review`。验收 A。
4. **R4 变更与重规划**：`requirement_change` + 影响分析 + 决策版本链。验收 D。
5. **R5 通用领域与阻塞**：非软件团队真实模型跑通；缺工具明确阻塞。验收 E。
6. **R6 开关与终止**：自主模式关闭、完成后继续、故障安全停止。验收 F/G/H。
7. **R7 交互外壳**：chat-first 三栏 + 四类消息视觉区分 + 工程视图降级。
8. **R8 安全边界**：鉴权 + 工具级审批 + 默认禁网；隔离方案待用户在 A/B/C 中拍板。

---

## 七、需要用户拍板的两件事（阻塞项，不自行假设）

1. **真实代码执行的隔离方案**：A 装 WSL2+Docker Desktop / B 低权限账户+ACL+防火墙 / C Job Object+默认禁网+目录白名单+危险操作审批（只能叫缓解）。本机无 Docker／podman、WSL 无发行版，**不选就没有真隔离**。
2. **真实模型验收的预算上限**：A–H 必须用真实模型跑，不能只用模拟器。历史真实跑上限为 $0.50，需要新的授权额度。