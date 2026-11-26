# AGENTS.md — 给后续接手的 AI 的工程约定

## 铁律

1. **不许伪造完成**。没跑过的测试不许写"通过"；没联调过的厂商不许写"已支持"。
2. **不许用假数据**。UI 上的进度、费用、通过率必须来自数据库。
3. **改完必须跑**：`pytest tests -q` + `scripts/smoke.ps1`，两者都绿才能说改完了。
4. **不许削弱安全边界**。`tools.check_command` 的白名单/黑名单只能加不能减；`safe_path` 的比对逻辑不许简化。
5. **不许把 mock 当真实**。任何新增能力都要在 mock 与真实 provider 上都验证一次，UI 上必须能区分。

## 启动与调试

```powershell
cd backend
..\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8899
# 改前端后
cd frontend; npm run build
```

数据库在 `data/nexus.db`，工作区在 `workspace/<project_id>/`。重置演示数据：删 `data/nexus.db` 与 `workspace/` 后重启。

## 加一个新模型服务商

1. `gateway.py` 里加 Provider 子类，实现 `chat()`；若要流式，加 `stream()` 并让 `engine` 识别。
2. `_PROVIDER_CLASSES` 注册。
3. `Provider.capabilities` 里把 `tools/vision/long_context` 按实际能力填，不许默认 True。
4. 用 `/api/providers/{id}/test` 做一次真实连通测试，把结果贴进 PR 说明。

## 加一个新工具

1. `tools.py` 写函数，**必须**先 `safe_path` 或 `check_command`。
2. 在 `engine._audit_tool` 的位置落 `ToolCall`；被拒绝时落 `audit_logs(tool.denied)`。
3. 在 `agents.TEAM_TEMPLATE` 的 `tools` 字段里授权，默认不给。
4. 补一条单测，覆盖"越界被拒"。

## 改状态机

- 状态枚举改动必须同步 `docs/ARCHITECTURE.md` 的状态图与 `api.py` 的 `task_statuses`。
- 任何新状态都要回答两个问题：崩溃恢复后它变成什么？急停时它变成什么？

## 提交规范

`feat(gateway): 支持 Anthropic 流式`、`fix(engine): 急停后 RUNNING 置 CANCELLED`、`docs(security): 补充未隔离项`。一次提交只做一件事。
