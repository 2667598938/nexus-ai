# NEXUS AI

多模型、多智能体协同项目工作台。给一个需求，系统自己开会、裁决、拆任务、写文件、跑测试、独立审查、返工，直到验收或明确阻塞。

不是聊天软件，也不是模型切换器。

## 现在能做什么（已实测）

- 创建项目 → 自动开一场会：产品、架构、测试、审查四个角色**互相看不到对方初始答案**地给出立场，再交叉质疑，最后由项目主控裁决并冻结决策
- 自动拆解任务，带依赖关系、产出文件清单、验收标准、执行者与审查者
- **DAG 分层并行调度**：同层无依赖任务并行执行，产出文件重叠时强制串行（文件级写锁）
- 执行任务时**真的写文件到磁盘**：`workspace/<project_id>/`，每次写入记录版本与 sha256；长文件走**锚点分块续写**，落盘前过**语法门禁**（`node --check` / `compile()` / JSON 解析 / 标签与花括号平衡），不通过自动定点修复一次
- 测试角色给出命令并**真的在受限子进程里跑**（白名单准入 + Windows Job Object 限额），退出码非 0 直接判 FAIL
- 审查者由**另一个厂商的模型**担任，只看证据不看开发自述；审查意见逐条回查真实文件，回查不到判 UNVERIFIED 并交第三方厂商仲裁；不通过就返工，最多 3 次
- 调用前原子预留预算、调用后原子结算；预算耗尽自动停止并生成审批单；输出 token 明显超申请额度时写 `cost.overrun` 审计并推界面
- 紧急停止：取消调度、把执行中任务置 CANCELLED、清零预留
- 服务重启后 `RUNNING` 任务回到 `READY`，已完成任务不重跑
- 全程 SSE 实时推送，所有消息/工具调用/决策/费用/span 落库

## 界面（9 个视图）

协作会议室（虚拟滚动）、任务看板、**任务依赖图**（SVG 自绘拓扑）、文件与证据、**返工差异**（Myers O(ND) 行级差分，统一/并排双视图）、**调用瀑布**（span 时间轴）、调用明细、模型接入、团队配置。`Ctrl+K` 命令面板支持中文子序列与英文别名模糊检索。

`frontend/src/algo/` 下四个模块是 TypeScript 手写实现，无第三方算法库：`diff.ts`（Myers）、`graph.ts`（分层 + 重心排序 + 贝塞尔布线）、`fuzzy.ts`（子序列打分）、`virtual.ts`（前缀和高度缓存 + 二分定位）。

## 快速开始（Windows）

```powershell
# 1. 后端依赖
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# 2. 前端构建（只需在改前端时执行）
cd frontend
npm install
npm run build
cd ..

# 3. 启动
cd backend
..\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8899
```

打开 <http://127.0.0.1:8899>。首次启动会自动建一个「本地确定性模拟器」，用于离线跑通全链路；它标记为 mock，不会冒充任何真实厂商。

## 接真实模型

在界面的**模型接入**页新增服务商：选厂商预设（26 家）或自定义 `base_url`，填 Key，逐个模型填每百万 token 的输入/输出价格，点「测试」确认连通，再去**团队配置**页把 6 个职责逐行绑到具体模型。免费模型勾「免费」即可放行 0 单价。API Key 用 Fernet 加密后入库，明文不落库、不进日志、不下发前端。

支持四类协议：

| kind | 适用 | 流式 |
|---|---|---|
| `openai` | OpenAI、DeepSeek、通义、豆包、Kimi、OpenRouter、Ollama、任何 OpenAI 兼容端点 | 支持 |
| `anthropic` | Claude Messages API | 非流式（SSE 只推开始/结束） |
| `gemini` | Google generateContent | 非流式 |
| `mock` | 离线验收 | 非流式，秒回 |

## 目录

```
backend/app/
  config.py     路径、主密钥、加密
  db.py         16 张表（SQLAlchemy 2.0）+ 轻量列迁移
  gateway.py    四类协议适配 + 思考开关 + 成本计算 + 重试
  agents.py     团队模板、四层上下文、原子预算预留/结算
  retrieval.py  BM25 召回 + 抽取式摘要压缩
  dag.py        环检测、最长路径分层、Kahn 拓扑、重心排序
  codegen.py    分块续写锚点、停滞检测、语法门禁
  verify.py     审查证据回查（行号/引文/片段/缺失断言）
  tracing.py    span 树与瀑布聚合
  winjob.py     Windows Job Object 进程容器
  tools.py      受控文件读写、白名单命令执行、Git
  engine.py     会议室、DAG 并行状态机、返工、仲裁、急停、恢复
  api.py        路由 + SSE
  main.py       入口 + 静态托管
backend/tests/  34 项单测（独立临时数据目录，不碰生产库）
benchmarks/     缺陷评测台（gate/e2e/real 三种口径）+ 报告
frontend/src/   Vue 3 工作台 9 视图；src/algo/ 为 TypeScript 手写算法
docs/           调研、架构、数据库、安全、验收、已知问题、v0.5 规划
scripts/        smoke.ps1 三场景验收；real_run.py 真实跨厂商闭环
```

## 验收

```powershell
# 零成本：确定性缺陷评测 + 全流程模拟器
.\.venv\Scripts\python.exe benchmarks\run.py

# 零成本：单测
cd backend; ..\.venv\Scripts\python.exe -m pytest tests -q

# 真实扣费：跨厂商团队跑完整返工闭环（必须显式 --allow-spend）
.\.venv\Scripts\python.exe scripts\real_run.py --allow-spend --budget 0.5
```

评测口径严格分开：`gate` 是离线确定性样本 + 人工标注 ground truth，`e2e` 是本地模拟器跑完整流水线，`real` 才是真实厂商。**mock 结果不作为产品能力证据**。

## 已知边界

- **没有容器隔离**：命令在白名单 + Job Object 限额的受限子进程里跑，但与宿主同用户、同网络。这是本版最大的安全短板，见 `docs/SECURITY.md`
- 记忆召回是 BM25 词法检索，没有向量语义召回
- 前端只有 `src/algo/**` 是 TypeScript，组件仍是 JS
- 需求变更不重算已完成任务；模型降级未实现

细节见 `docs/KNOWN_ISSUES.md`。
