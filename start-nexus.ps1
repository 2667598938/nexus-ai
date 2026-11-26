# NEXUS 本机启动脚本
# 作用：检查后端是否在跑 → 没跑就启动（后台隐藏窗口、日志落 data\）→ 等就绪 → 打开浏览器
# 双击「启动NEXUS.cmd」即可，不需要命令行

param([switch]$NoBrowser)

$ErrorActionPreference = "Stop"
$root    = Split-Path -Parent $MyInvocation.MyCommand.Path
$py      = Join-Path $root ".venv\Scripts\python.exe"
$backend = Join-Path $root "backend"
$log     = Join-Path $root "data\server.log"
$err     = Join-Path $root "data\server.err"
$url     = "http://127.0.0.1:8899"

function Test-Up {
    try { (Invoke-RestMethod "$url/api/health" -TimeoutSec 2).ok -eq $true } catch { $false }
}

if (-not (Test-Path $py)) {
    Write-Host "找不到虚拟环境：$py" -ForegroundColor Red
    Write-Host "先执行：python -m venv .venv 然后 pip install -r requirements.txt"
    Read-Host "按回车关闭"
    exit 1
}

if (-not (Test-Up)) {
    Write-Host "启动 NEXUS 后端 ..."
    Start-Process -FilePath $py `
        -ArgumentList @("-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "8899") `
        -WorkingDirectory $backend -WindowStyle Hidden `
        -RedirectStandardOutput $log -RedirectStandardError $err
    for ($i = 0; $i -lt 40; $i++) {
        Start-Sleep -Milliseconds 500
        if (Test-Up) { break }
    }
}

if (Test-Up) {
    Write-Host "已就绪：$url" -ForegroundColor Green
    if (-not $NoBrowser) {
        Start-Process $url
        Start-Sleep -Seconds 2
    }
} else {
    Write-Host "启动失败。错误日志：" -ForegroundColor Red
    if (Test-Path $err) { Get-Content $err -Tail 20 }
    Read-Host "按回车关闭"
}
