# Clean-stop the UniHive MCP gateway that was started by watchdog_gateway.ps1
# (or a manual run_gateway_detached.ps1 invocation).
#
# Strategy:
#   1) Write logs/.stop_watchdog sentinel → watchdog loop top check sees it
#      and exits without relaunching.
#   2) Kill the whole process tree (taskkill /T /F) for the pid in
#      logs/gateway.pid; if that pid is missing/stale, sweep processes whose
#      command line matches the gateway launch patterns.
#      Tree kill is mandatory: unihive.exe is only a launcher stub, the real
#      uvicorn server is its python.exe child (which spawns tqcenter workers).
#      Stopping the launcher alone leaves the python child holding the port —
#      observed 2026-11-21: pid file held a dead launcher while python still
#      listened on 18080, so the next start hit EADDRINUSE.
#   3) Stop the scheduled task itself so schtasks /End triggers task scheduler
#      to tear down the watchdog host powershell.exe. This guarantees the
#      watchdog exits within a few seconds; without it, the watchdog would only
#      exit on its own loop iteration (≤ PollSeconds delay).
#
# Safe to run multiple times (idempotent: removing a missing sentinel is a no-op,
# Stop-Process on a dead pid is a no-op).

$ErrorActionPreference = 'Stop'

$ScriptsDir = Split-Path -Parent $PSCommandPath
$Root       = Split-Path -Parent $ScriptsDir
$LogDir     = Join-Path $Root 'logs'
$PidFile    = Join-Path $LogDir 'gateway.pid'
$Sentinel   = Join-Path $LogDir '.stop_watchdog'

# 1) sentinel
"user-initiated stop at $(Get-Date -Format o)" | Set-Content -Path $Sentinel -Encoding UTF8
Write-Output "wrote stop sentinel: $Sentinel"

# 2) gateway process tree
#
# taskkill /T 是唯一可靠的杀法: launcher (unihive.exe) -> python.exe (uvicorn)
# -> tqcenter worker 是三层父子链, Stop-Process launcher 只断第一层。
function Stop-ProcessTree {
    param([int]$TargetPid)
    if (-not (Get-Process -Id $TargetPid -EA SilentlyContinue)) {
        Write-Output "pid=$TargetPid already gone"
        return
    }
    # 必须经 cmd /c 包一层: EAP=Stop 下 `& taskkill ... 2>&1` 会把 stderr 变成
    # NativeCommandError 并直接终止脚本 (整树 kill 时后一个 pid 必然已死, 100% 命中)。
    # cmd /c 只回传退出码, stderr 收进 $out, 不抛异常。
    $out = & cmd /c "taskkill /PID $TargetPid /T /F 2>&1"
    if ($LASTEXITCODE -eq 0) {
        Write-Output "stopped tree pid=$TargetPid"
    } elseif (-not (Get-Process -Id $TargetPid -EA SilentlyContinue)) {
        # 竞态: 前一个 /T kill 已经把它带走了, taskkill 报"没有找到进程"。
        Write-Output "pid=$TargetPid gone (already killed with its parent)"
    } else {
        Write-Output "taskkill pid=$TargetPid failed (exit $LASTEXITCODE): $($out -join ' ')"
    }
}

# 候选 pid: 先信 pid 文件, 再用命令行扫兜底 (pid 文件可能是已死的 launcher)。
$targets = @()
$pid_ = $null
if (Test-Path $PidFile) {
    $line = (Get-Content $PidFile -EA SilentlyContinue | Select-Object -First 1)
    if (-not [string]::IsNullOrWhiteSpace($line)) {
        $tmp = 0
        if ([int]::TryParse($line.Trim(), [ref]$tmp)) { $pid_ = $tmp }
    }
}

if ($pid_ -and (Get-Process -Id $pid_ -EA SilentlyContinue)) {
    $targets += $pid_
} elseif ($pid_) {
    Write-Output "pid file says $pid_ but no such process; sweeping by command line"
} else {
    Write-Output "no valid pid file; sweeping by command line"
}

# 命令行兜底: 覆盖 launcher 已死但 python 子进程仍占端口的场景。
# `python -m src.unihive.gateway_server` 与 `unihive.exe --transport ...` 两种启动
# 形式都要匹配; 排除本脚本自身的 powershell 进程。
$sweep = Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='unihive.exe'" -EA SilentlyContinue |
    Where-Object {
        $_.CommandLine -and (
            $_.CommandLine -like '*gateway_server*' -or
            ($_.CommandLine -like '*unihive.exe*' -and $_.CommandLine -like '*--transport*')
        )
    }
foreach ($p in $sweep) {
    if ($targets -notcontains [int]$p.ProcessId) { $targets += [int]$p.ProcessId }
}

if ($targets.Count -eq 0) {
    Write-Output "no gateway process found; nothing to stop"
} else {
    foreach ($t in $targets) { Stop-ProcessTree -TargetPid $t }
}

# 3) scheduled task — 让任务计划程序强杀 watchdog host。
#   /End 立即返回, 实际进程树清理是 task scheduler 在后台做的, 通常 < 5s 完成。
$taskName = 'UniHiveGateway'
# 旧实现用 schtasks + try/catch: 原生 exe 非零退出不抛异常, catch 恒不触发,
# 任务不存在时仍会调 /End 并输出「需要 '/TN' 的值」+ 退出码 1。
# 改用 ScheduledTasks 模块 (纯 cmdlet, 不经过原生 stderr, 不受
# $ErrorActionPreference='Stop' 干扰), 用 -ErrorAction SilentlyContinue 表达"没有"。
$taskExists = $false
try {
    $taskExists = $null -ne (Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue)
} catch {
    $taskExists = $false
}
if ($taskExists) {
    Write-Output "ending scheduled task: $taskName"
    try {
        Stop-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
    } catch {
        Write-Output "Stop-ScheduledTask failed (ignored): $_"
    }
} else {
    Write-Output "no scheduled task '$taskName'; watchdog not running via task scheduler"
}

Write-Output "stop complete (sentinel left in place for any future watchdog to consume)"

# 显式归零: 上面的 cmd /c taskkill 会把 $LASTEXITCODE 留成 128 (进程已不在),
# 不重置的话调用方 (supervisor / 用户脚本) 会误判 stop 失败。
exit 0