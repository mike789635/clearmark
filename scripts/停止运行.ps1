# ClearMark 停止脚本（PowerShell）
# 只结束「本程序目录启动的」pythonw 进程，不再 taskkill /IM 全杀。
# 匹配策略：
#   A. 命令行同时包含本脚本所在目录 和 app.py  -> 精确命中本程序
#   B. 兜底：监听 8000-8099 且进程名为 pythonw  -> 命中端口被抢/路径被改名的情形
# 两轮都只针对 pythonw，不会误杀用户其它 Python 图形程序。

$ErrorActionPreference = "SilentlyContinue"

$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$rootPattern = [regex]::Escape($root)

$killed = @{}

# ---- A. 按命令行精确匹配 ----
$procs = Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'"
foreach ($p in $procs) {
    $cmd = [string]$p.CommandLine
    if ($cmd -match $rootPattern -and $cmd -match "app\.py") {
        Write-Host ("[A] stopping PID={0}" -f $p.ProcessId)
        Stop-Process -Id $p.ProcessId -Force
        $killed[$p.ProcessId] = $true
    }
}

# ---- B. 端口兜底（8000-8099，与 find_free_port 的范围对齐）----
$ports = 8000..8099
$conns = Get-NetTCPConnection -State Listen -LocalPort $ports
foreach ($c in $conns) {
    $procId = $c.OwningProcess
    if ($killed.ContainsKey($procId)) { continue }
    $proc = Get-Process -Id $procId
    if ($proc -and $proc.ProcessName -eq "pythonw") {
        Write-Host ("[B] stopping PID={0} (port {1})" -f $procId, $c.LocalPort)
        Stop-Process -Id $procId -Force
        $killed[$procId] = $true
    }
}

if ($killed.Count -eq 0) {
    Write-Host "ClearMark is not running."
} else {
    Write-Host ("ClearMark stopped. ({0} process(es))" -f $killed.Count)
}
