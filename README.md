# NEXUS AI

多模型、多智能体协同项目工作台。给一个需求，系统自己开会、裁决、拆任务、写文件、跑测试、独立审查、返工，直到验收或明确阻塞。

不是聊天软件，也不是模型切换器。

## 现在能做什么（已实测）

- 创建项目 → 自动开一场会：产品、架构、测试、审查四个角色**互相看不到对方初始答案**地给出立场，再交叉质疑，最后由项目负责人裁决并冻结决策
- 自动拆解 3–5 个任务，带依赖关系、验收标准、执行者与审查者
- 执行任务时**真的写文件到磁盘**：`workspace/<project_id>/`，每次写入记录版本与 sha256
- 测试角色给出命令并**真的在受限子进程里跑**，退出码非 0 直接判 FAIL
- 审查者由**另一个智能体实例**担任，只看证据不看开发自述；不通过就返工，最多 3 次
- 调用前预留预算、调用后结算；预算耗尽自动停止并生成审批单
- 紧急停止：取消调度、把执行中任务置 CANCELLED、清零预留
- 服务重启后 `RUNNING` 任务回到 `READY`，已完成任务不重跑
- 全程 SSE 实时推送，所有消息/工具调用/决策/费用落库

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

在 `/api/providers` 新增服务商（或直接改数据库），写入 `kind`、`base_url`、`api_key`、`models`（含每百万 token 的输入/输出价格）。API Key 用 Fernet 加密后入库，明文不落库、不进日志、不下发前端。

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
  db.py         13 张表（SQLAlchemy 2.0）
  gateway.py    四类协议适配 + 成本计算 + 重试
  agents.py     团队模板、四层上下文、预算预留/结算
  tools.py      受控文件读写、受限命令执行、Git
  engine.py     会议室、DAG 状态机、返工、急停、恢复
  api.py        路由 + SSE
  main.py       入口 + 静态托管
frontend/src/   Vue 3 工作台（会议室/看板/证据三视图）
docs/           调研、架构、数据库、安全、验收、已知问题
scripts/smoke.ps1  三场景验收脚本
```

## 验收

```powershell
pwsh -File scripts\smoke.ps1
```

当前结果（2026-11-26 实测）：

- 场景一：不输入"继续"，自动跑完 3 个任务，20 条消息，$0.0401，状态 `completed`
- 场景四：预算 $0.002，首轮即中止，生成 `budget` 审批单
- 场景九：运行中急停，状态 `stopped`，预留归零，未完成任务 `CANCELLED`
- 安全单测：7 项全过（路径穿越、绝对路径、`.git` 保护、危险命令、工作区内正常执行）

## 已知边界

- **没有容器隔离**：当前环境无 Docker，命令在受限子进程里跑，与宿主同用户。这是本版最大的安全短板，见 `docs/SECURITY.md`
- 任务串行执行，不支持并行
- 前端是 JS 不是 TS
- 真实厂商未联调（无可用 Key），全部链路验证基于 mock provider

细节见 `docs/KNOWN_ISSUES.md`。
