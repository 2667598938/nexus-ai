# 安全说明

## 一句话

本版**没有容器隔离**。它是"受限执行"，不是"安全边界"。任何声称"AI 可以随便跑命令但很安全"的说法都不成立，这里如实说明。

## 已实现的五道闸

| 闸 | 实现 | 验证 |
|---|---|---|
| 路径越界 | `safe_path` 把目标 `resolve` 后与项目根做 `commonpath` 比对；拒绝 `..`、绝对路径、跨盘符、`.git` | 单测 4 项通过 |
| 命令准入 | **白名单** `ALLOWED_HEADS`（node/python/py/deno/bun/findstr/type/dir/echo/more/sort/find/grep/cat/ls/head/tail/wc）+ git 只读子命令；黑名单仍保留（`rm -rf`、`del /s`、`format`、`reg`、`net user`、`schtasks`、`wmic`、`bcdedit`、`takeown`、`curl/wget`、`git push`、`docker`、`sc` 等） | 单测通过 |
| 命令内绝对路径 | 出现 `C:\`、`/etc/`、`\\`、`~/` 直接拒绝 | 单测 1 项通过 |
| 资源与进程树 | **Windows Job Object**（`winjob.py`，ctypes 调 kernel32）：`KILL_ON_JOB_CLOSE` + `PROCESS_MEMORY` + `JOB_MEMORY` + `ACTIVE_PROCESS`，512MB/进程、8 进程上限；退出时关句柄连带杀全进程树 | 实测 `contained=true` |
| 环境变量 | 子进程只继承 PATH/SYSTEMROOT/TEMP 等 10 个变量，**不传任何 API Key** | 代码可见 |

命令切段是**引号感知**的（`_split_segments`）：`node -e "if(a&&b){...}"` 里的 `&&` 是 JS 运算符，不是命令分隔符。早先按字符串切会误判，既可能误拒也可能漏放。引擎内部的 git 操作走 `trusted=True`，模型输出一律走白名单。

附加：单次命令 60 秒超时（超时先 `job.terminate()` 再 kill 再 communicate）；stdout/stderr 截断 4000 字符；单文件写入上限 512KB；所有调用落 `tool_calls` + `audit_logs`。

**策略拒绝不等于代码缺陷**：命令被白名单挡下时，引擎回喂拒绝原因让测试角色重写一次；仍不合规则把测试标为"未执行"，交审查按文件证据判断。早先把拒绝当成退出码 126 的测试失败，导致过一次无谓的两轮返工。

## 明确未做到的

1. **进程与宿主同用户**。Job Object 限住了内存与进程数，但没有限住文件系统与网络。子进程仍能读取当前用户可读的所有文件；路径检查只约束"通过本项目 API 访问"，不约束命令内部的任意读取。白名单内的 `python`/`node` 脚本可以做任何事。
2. **无网络出口限制**。除 curl/wget 等命令名外，Python/Node 脚本可直接发 HTTP 请求。需要真正的网络隔离只能靠容器或防火墙。
3. **无 CPU 与磁盘配额**。Job Object 只设了内存与进程数，CPU 时间和磁盘写入量未限。
4. **提示注入未做检测**。外部网页、文档、工具返回值理论上可携带指令；当前只有"系统提示词里声明外部内容不可信"这一层约束，没有输入侧过滤器。这是已知缺口。
5. **审计不可防篡改**。日志写在同一个数据库里，攻击者若已能写库，也能改日志。生产需要 append-only 存储或外部日志服务。
6. **无鉴权**。`/api` 只监听 127.0.0.1，但本机任意进程都能调用，包括发起花钱的模型请求。

## 要升级到"真的安全"，按顺序做

1. 命令执行改成容器：`docker run --rm --network=none --memory=512m --cpus=1 -v workspace:/work`，超时 `--stop-timeout`。改动点只在 `tools.run_command`，Job Object 那层可保留作为双保险。
2. 网络白名单：容器内 `--network=none`，需要联网的工具单独走代理并记录域名。
3. 提示注入：对外部内容做"数据/指令"分隔标记，工具返回值统一加 `[UNTRUSTED]` 前缀，模型侧提示词明确降权。
4. 审计外置：写本地 append-only 文件 + 每日哈希链。

## API Key

- Fernet 对称加密，主密钥在 `.env` 的 `NEXUS_MASTER_KEY`（首次启动自动生成）
- 数据库中只存密文；`/api/providers` 只返回 `abcd****wxyz` 掩码
- 不写日志、不进前端、不传子进程
- 风险：主密钥与数据库同机。若整机被拿走，等于明文。生产应把主密钥放系统钥匙串或独立 secret manager。

## 需要用户授权的操作

当前实现只对"预算耗尽"和"任务重试超限"生成审批单。以下操作在设计上应走审批但本版未实现：删除文件、部署、公开发布、发送外部消息、Git 远程推送。
