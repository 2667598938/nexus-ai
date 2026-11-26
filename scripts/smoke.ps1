# NEXUS 验收脚本：三个真实场景（自动推进 / 预算中止 / 紧急停止）
# 用法：pwsh -File scripts\smoke.ps1 -Base http://127.0.0.1:8899
param(
  [string]$Base = "http://127.0.0.1:8899"
)

function NewProject([string]$name, [double]$budget) {
  $body = @{
    name        = $name
    brief       = "做一个可在浏览器离线使用的待办事项应用：支持新增、标记完成、删除，刷新页面后数据不丢失。"
    constraints = "单页、零依赖、不联网"
    budget_usd  = $budget
  } | ConvertTo-Json -Depth 5
  Invoke-RestMethod -Method Post -Uri "$Base/api/projects" -Body $body -ContentType "application/json; charset=utf-8"
}

function WaitSettled([string]$id, [int]$max = 90) {
  $d = $null
  for ($i = 0; $i -lt $max; $i++) {
    Start-Sleep -Milliseconds 700
    $d = Invoke-RestMethod -Uri "$Base/api/projects/$id"
    if ($d.project.status -in @("completed", "blocked", "stopped")) { break }
  }
  return $d
}

Write-Output "===== 场景一：不输入继续，自动推进到验收 ====="
$p1 = NewProject "待办事项应用" 0.5
Invoke-RestMethod -Method Post -Uri "$Base/api/projects/$($p1.id)/start" | Out-Null
$d1 = WaitSettled $p1.id
Write-Output ("最终状态：" + $d1.project.status + " 花费：" + $d1.project.spent_usd + " 消息：" + $d1.messages.Count)
foreach ($t in $d1.tasks) { Write-Output ("  " + $t.status + " | " + $t.title + " | 尝试 " + $t.attempts) }
Write-Output ("  决策：" + $d1.decisions.Count + " 审批：" + $d1.approvals.Count)

Write-Output ""
Write-Output "===== 场景四：极低预算触发停止 ====="
$p2 = NewProject "低预算待办应用" 0.002
Invoke-RestMethod -Method Post -Uri "$Base/api/projects/$($p2.id)/start" | Out-Null
$d2 = WaitSettled $p2.id 40
Write-Output ("最终状态：" + $d2.project.status + " 花费：" + $d2.project.spent_usd + " / 预算 " + $d2.project.budget_usd)
foreach ($a in $d2.approvals) { Write-Output ("  审批：" + $a.kind + " | " + $a.reason) }

Write-Output ""
Write-Output "===== 场景九：运行中紧急停止 ====="
$p3 = NewProject "急停测试" 0.5
Invoke-RestMethod -Method Post -Uri "$Base/api/projects/$($p3.id)/start" | Out-Null
Start-Sleep -Milliseconds 900
$stop = Invoke-RestMethod -Method Post -Uri "$Base/api/projects/$($p3.id)/stop"
Write-Output ("停止响应：" + ($stop | ConvertTo-Json -Compress))
Start-Sleep -Seconds 2
$d3 = Invoke-RestMethod -Uri "$Base/api/projects/$($p3.id)"
Write-Output ("最终状态：" + $d3.project.status + " 预留：" + $d3.project.reserved_usd + " 消息：" + $d3.messages.Count)

Write-Output ""
Write-Output "===== 审计与工具调用（场景六：越界访问会留痕） ====="
$audit = Invoke-RestMethod -Uri "$Base/api/projects/$($p1.id)/audit"
Write-Output ("审计条数：" + $audit.Count)
$tools = Invoke-RestMethod -Uri "$Base/api/projects/$($p1.id)/toolcalls"
foreach ($t in $tools | Select-Object -First 4) { Write-Output ("  工具 " + $t.tool + " exit=" + $t.exit_code + " ok=" + $t.ok) }
Write-Output ("文件：")
$files = Invoke-RestMethod -Uri "$Base/api/projects/$($p1.id)/files"
foreach ($f in $files.files) { Write-Output ("  " + $f.path + " (" + $f.size + "B)") }
