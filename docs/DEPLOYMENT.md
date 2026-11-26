# 部署说明

## Windows 本机（当前验证环境）

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
cd frontend; npm install; npm run build; cd ..
cd backend
..\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8899
```

访问 <http://127.0.0.1:8899>。前端产物由 FastAPI 直接托管，无需 nginx。

开机自启（可选）：

```powershell
# 用任务计划程序创建"登录时运行"，命令同上，工作目录填 backend
```

## Linux（Ubuntu 22.04 / 24.04）

```bash
sudo apt update && sudo apt install -y python3.12 python3.12-venv nginx
cd /opt/nexus && python3.12 -m venv .venv && .venv/bin/pip install -r requirements.txt
cd frontend && npm ci && npm run build && cd ..
```

systemd（`/etc/systemd/system/nexus.service`）：

```ini
[Unit]
Description=NEXUS AI
After=network.target

[Service]
Type=simple
User=nexus
WorkingDirectory=/opt/nexus/backend
ExecStart=/opt/nexus/.venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8899
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
```

nginx 关键项（SSE 必须关闭缓冲）：

```nginx
location / {
    proxy_pass http://127.0.0.1:8899;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_buffering off;
    proxy_read_timeout 3600s;
}
```

> 注意：若已有 `server_name _` 的默认站点，先确认不冲突再启用。

## Docker（未验证，下一阶段）

当前环境无 Docker，镜像未构建。计划：

- 后端镜像 `python:3.12-slim`，挂载 `data/` 与 `workspace/`
- 执行器单独镜像，`--network=none --memory=512m --cpus=1`，通过 `docker exec` 替换 `tools.run_command`
- 前端在构建阶段 `npm run build`，产物打进后端镜像

## 数据与备份

- 数据库：`data/nexus.db`
- 项目文件：`workspace/<project_id>/`
- 备份：两者一起拷贝；`data/.env` 里的 `NEXUS_MASTER_KEY` 必须一起备份，否则密钥无法解密

## 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `NEXUS_DATA_DIR` | `./data` | 数据库与日志 |
| `NEXUS_WORKSPACE_DIR` | `./workspace` | 项目工作区根 |
| `NEXUS_MASTER_KEY` | 自动生成 | API Key 加密主密钥，**勿丢** |
| `NEXUS_MAX_CALL_SECONDS` | 120 | 单次模型调用超时 |
| `NEXUS_MAX_TOKENS` | 2048 | 默认最大输出 |
| `NEXUS_MAX_AUTO_CALLS` | 400 | 单轮自动调度上限 |
