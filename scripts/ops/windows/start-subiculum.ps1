<#
.SYNOPSIS
    Startup and logon-persistence entrypoint for Subiculum on Windows (Scheduled Task with Normal priority).
.DESCRIPTION
    Enforces strict anti-split-brain and pre-flight validation:
      1. Runs Python load_config_file pre-flight (.toml or .json) to verify config isolation and role match.
      2. Refuses to start if mcp_port (or primary sync_port) is already occupied.
      3. Registers logon Scheduled Task with Priority=5 (Normal), rotating logs (10MiB x 5), and waits for /ready==200.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("primary", "replica")]
    [string]$Role,

    [Parameter(Mandatory = $true)]
    [string]$ConfigPath,

    [Parameter(Mandatory = $true)]
    [string]$PythonExe,

    [Parameter(Mandatory = $true)]
    [string]$RepoRoot,

    [string]$TaskName = "",
    [int]$ReadyTimeoutSec = 120
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

if (-not (Test-Path -LiteralPath $PythonExe)) { throw "PythonExe not found: $PythonExe" }
if (-not (Test-Path -LiteralPath $ConfigPath)) { throw "ConfigPath not found: $ConfigPath" }
if (-not (Test-Path -LiteralPath $RepoRoot)) { throw "RepoRoot not found: $RepoRoot" }

$cfgFull = (Resolve-Path -LiteralPath $ConfigPath).Path
$pyFull = (Resolve-Path -LiteralPath $PythonExe).Path
$repoFull = (Resolve-Path -LiteralPath $RepoRoot).Path

# Validate config via Python BEFORE any file creation
$prevPyPath = $env:PYTHONPATH
$env:PYTHONPATH = $repoFull
$env:PYTHONUTF8 = "1"
$validateOut = & $pyFull -c "import json, sys; from pathlib import Path; from subiculum.config import load_config_file; c = load_config_file(Path(sys.argv[1])); assert c.role == sys.argv[2], f'role mismatch: {c.role}'; print(json.dumps({'data_dir': str(c.data_dir.resolve()), 'mcp_port': c.mcp_port, 'sync_port': c.sync_port, 'role': c.role, 'deployment_mode': c.deployment_mode}))" $cfgFull $Role
$valRc = $LASTEXITCODE
$env:PYTHONPATH = $prevPyPath
if ($valRc -ne 0) {
    throw "Config validation failed (rc=$valRc): $validateOut"
}

$validated = $validateOut | ConvertFrom-Json
$dataDir = [string]$validated.data_dir
$mcpPort = [int]$validated.mcp_port
$syncPort = [int]$validated.sync_port
$deployMode = [string]$validated.deployment_mode

# Refuse if target port(s) are already occupied (prevents accidental dual-primary collision)
$portsToGuard = @($mcpPort)
if ($Role -eq "primary") { $portsToGuard += $syncPort }
foreach ($p in $portsToGuard) {
    $busy = @(Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue)
    if ($busy.Count -gt 0) {
        $owners = ($busy | ForEach-Object { "$($_.LocalAddress):$($_.LocalPort)(PID=$($_.OwningProcess))" }) -join ", "
        throw "Refusing startup: port $p is already in use by $owners. Stop prior service first."
    }
}

if (-not (Test-Path -LiteralPath $dataDir)) {
    New-Item -ItemType Directory -Path $dataDir -Force | Out-Null
}
$logDir = Join-Path $dataDir "logs"
if (-not (Test-Path -LiteralPath $logDir)) {
    New-Item -ItemType Directory -Path $logDir -Force | Out-Null
}

$rotLog = Join-Path $logDir "subiculum-$Role.log"
$stdoutLog = Join-Path $logDir "subiculum-$Role.stdout.log"
$stderrLog = Join-Path $logDir "subiculum-$Role.stderr.log"
$pidFile = Join-Path $dataDir "subiculum-$Role.pid"
$metaFile = Join-Path $dataDir "subiculum-$Role.meta.json"
$runnerScript = Join-Path $logDir "run-subiculum-$Role.ps1"

if (-not $TaskName) {
    $TaskName = "Subiculum-$Role-$mcpPort"
}

$wrapperContent = @"
`$ErrorActionPreference = 'Stop'
`$env:PYTHONPATH = '$($repoFull.Replace("'", "''"))'
`$env:PYTHONUTF8 = '1'
`$env:PYTHONIOENCODING = 'utf-8'
`$env:NO_PROXY = '127.0.0.1,localhost,100.64.0.0/10'
`$env:HTTP_PROXY = ''
`$env:HTTPS_PROXY = ''
`$env:ALL_PROXY = ''
function Format-WinArg([string]`$Value) {
    if (`$Value -match '[\s"]') {
        `$escaped = `$Value -replace '(\\*)"', '`$1`$1\"'
        `$escaped = `$escaped -replace '(\\+)$', '`$1`$1'
        return '"' + `$escaped + '"'
    }
    return `$Value
}
`$argList = @(
    '-u', '-m', 'subiculum.cli.main', 'serve',
    '--role', '$Role',
    '--config', (Format-WinArg '$($cfgFull.Replace("'", "''"))'),
    '--log-file', (Format-WinArg '$($rotLog.Replace("'", "''"))')
)
`$p = Start-Process -FilePath '$($pyFull.Replace("'", "''"))' ``
    -ArgumentList `$argList ``
    -WorkingDirectory '$($repoFull.Replace("'", "''"))' ``
    -RedirectStandardOutput '$($stdoutLog.Replace("'", "''"))' ``
    -RedirectStandardError '$($stderrLog.Replace("'", "''"))' ``
    -WindowStyle Hidden ``
    -PassThru
`$null = `$p.Handle
try { `$p.PriorityClass = [System.Diagnostics.ProcessPriorityClass]::Normal } catch {}
Set-Content -LiteralPath '$($pidFile.Replace("'", "''"))' -Value `$p.Id -Encoding ASCII
`$p.WaitForExit()
exit `$p.ExitCode
"@
Set-Content -LiteralPath $runnerScript -Value $wrapperContent -Encoding UTF8

$action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$runnerScript`""
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
# Priority 5 = Normal (Windows Task Scheduler default 7 = BelowNormal, which throttles hybrid P/E cores)
$settings = New-ScheduledTaskSettingsSet -Priority 5 -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited

$taskRegistered = $false
$taskStarted = $false
$startMarkerUtc = $null
$probeOk = $false
$probeBody = $null
$lastErr = ""

function Invoke-StartupFailureCleanup {
    if ($taskRegistered) {
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    }
    # Only touch PID file / worker processes when THIS invocation actually launched the task
    if ($taskStarted -and $null -ne $startMarkerUtc) {
        $cfgEsc = [regex]::Escape($cfgFull)
        $cfgArgPattern = "(?i)(?:^|\s)--config(?:\s+|=)(?:`"$cfgEsc`"|'$cfgEsc'|$cfgEsc)(?=\s|$)"
        if (Test-Path -LiteralPath $pidFile) {
            $failPid = (Get-Content -LiteralPath $pidFile -Raw -ErrorAction SilentlyContinue).Trim()
            if ($failPid -match '^\d+$') {
                $failProc = Get-Process -Id ([int]$failPid) -ErrorAction SilentlyContinue
                $failCim = Get-CimInstance Win32_Process -Filter "ProcessId = $([int]$failPid)" -ErrorAction SilentlyContinue
                $thresholdUtc = $startMarkerUtc.AddSeconds(-2)
                $parentValid = $false
                $parentCimStartUtc = $null
                $parentProcStartUtc = $null
                if (($null -ne $failProc) -and ($null -ne $failCim) -and ($null -ne $failCim.CreationDate)) {
                    try {
                        $null = $failProc.Handle
                        $parentProcStartUtc = $failProc.StartTime.ToUniversalTime()
                        $parentCimStartUtc = $failCim.CreationDate.ToUniversalTime()
                        $parentValid = (
                            ([math]::Abs(($parentProcStartUtc - $parentCimStartUtc).TotalSeconds) -le 2.0) -and
                            ($parentCimStartUtc -ge $thresholdUtc) -and
                            ($parentProcStartUtc -ge $thresholdUtc)
                        )
                    } catch {
                        $parentValid = $false
                    }
                }
                if ($parentValid -and ([string]$failCim.CommandLine -match '(?i)\bsubiculum\.cli\.main\b') -and ([string]$failCim.CommandLine -match $cfgArgPattern)) {
                    $children = @(Get-CimInstance Win32_Process -Filter "ParentProcessId = $([int]$failPid)" -ErrorAction SilentlyContinue)
                    foreach ($ch in $children) {
                        $chProc = Get-Process -Id ([int]$ch.ProcessId) -ErrorAction SilentlyContinue
                        $childValid = $false
                        if (($null -ne $chProc) -and ($null -ne $ch.CreationDate)) {
                            try {
                                $null = $chProc.Handle
                                $chProcStartUtc = $chProc.StartTime.ToUniversalTime()
                                $chCimStartUtc = $ch.CreationDate.ToUniversalTime()
                                $childValid = (
                                    ([math]::Abs(($chProcStartUtc - $chCimStartUtc).TotalSeconds) -le 2.0) -and
                                    ($chCimStartUtc -ge $thresholdUtc) -and
                                    ($chProcStartUtc -ge $thresholdUtc) -and
                                    ($chCimStartUtc -ge $parentCimStartUtc) -and
                                    ($chProcStartUtc -ge $parentProcStartUtc)
                                )
                            } catch {
                                $childValid = $false
                            }
                        }
                        if ($childValid -and ([string]$ch.CommandLine -match '(?i)\bsubiculum\.cli\.main\b') -and ([string]$ch.CommandLine -match $cfgArgPattern)) {
                            try { $chProc.Kill() } catch {}
                        }
                    }
                    try { $failProc.Kill() } catch {}
                }
            }
            Remove-Item -LiteralPath $pidFile -Force -ErrorAction SilentlyContinue
        }
    }
}

try {
    $startMarkerUtc = (Get-Date).ToUniversalTime()
    try {
        Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null
        $taskRegistered = $true
        if (Test-Path -LiteralPath $pidFile) { Remove-Item -LiteralPath $pidFile -Force -ErrorAction SilentlyContinue }
        Start-ScheduledTask -TaskName $TaskName
        $taskStarted = $true
    } catch {
        $principal2 = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType S4U -RunLevel Limited
        Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal2 -Force | Out-Null
        $taskRegistered = $true
        if (Test-Path -LiteralPath $pidFile) { Remove-Item -LiteralPath $pidFile -Force -ErrorAction SilentlyContinue }
        Start-ScheduledTask -TaskName $TaskName
        $taskStarted = $true
    }

    $readyUrl = "http://127.0.0.1:$mcpPort/ready"
    $deadline = (Get-Date).AddSeconds($ReadyTimeoutSec)

    while ((Get-Date) -lt $deadline) {
        Start-Sleep -Milliseconds 500
        try {
            $req = [System.Net.HttpWebRequest]::Create($readyUrl)
            $req.Proxy = $null
            $req.Timeout = 3000
            $resp = $req.GetResponse()
            $sr = New-Object System.IO.StreamReader($resp.GetResponseStream())
            $bodyText = $sr.ReadToEnd()
            $sr.Close()
            $resp.Close()
            $probeBody = $bodyText | ConvertFrom-Json
            if ($probeBody.role -eq $Role -and $probeBody.ready -eq $true) {
                $probeOk = $true
                break
            }
        } catch {
            $lastErr = $_.Exception.Message
        }
    }

    if (-not $probeOk) {
        $errTail = if (Test-Path -LiteralPath $stderrLog) { (Get-Content -LiteralPath $stderrLog -Tail 40) -join "`n" } else { "" }
        throw "Subiculum ($Role) failed /ready within ${ReadyTimeoutSec}s (task cleaned up). LastError=$lastErr`nSTDERR:`n$errTail"
    }
} catch {
    Invoke-StartupFailureCleanup
    throw
}

$launcherPid = if (Test-Path -LiteralPath $pidFile) { [int](Get-Content -LiteralPath $pidFile -Raw).Trim() } else { $null }
$launcherProc = if ($launcherPid) { Get-Process -Id $launcherPid -ErrorAction SilentlyContinue } else { $null }
$listener = Get-NetTCPConnection -LocalPort $mcpPort -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
$workerPid = if ($listener) { [int]$listener.OwningProcess } else { $launcherPid }
$workerCim = if ($workerPid) { Get-CimInstance Win32_Process -Filter "ProcessId = $workerPid" -ErrorAction SilentlyContinue } else { $null }
$workerProc = if ($workerPid) { Get-Process -Id $workerPid -ErrorAction SilentlyContinue } else { $null }
$regTask = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
$taskPriority = if ($regTask) { [int]$regTask.Settings.Priority } else { $null }
$workerPriorityClass = if ($workerProc) { [string]$workerProc.PriorityClass } else { $null }

$meta = [pscustomobject]@{
    role                  = $Role
    deployment_mode       = $deployMode
    task_name             = $TaskName
    task_priority         = $taskPriority
    config_path           = $cfgFull
    mcp_port              = $mcpPort
    sync_port             = $syncPort
    launcher_pid          = $launcherPid
    launcher_started_at   = if ($launcherProc) { $launcherProc.StartTime.ToUniversalTime().ToString("o") } else { $null }
    worker_pid            = $workerPid
    worker_parent_pid     = if ($workerCim) { [int]$workerCim.ParentProcessId } else { $null }
    worker_started_at     = if ($workerProc) { $workerProc.StartTime.ToUniversalTime().ToString("o") } else { $null }
    worker_priority_class = $workerPriorityClass
    rotating_log          = $rotLog
}
$meta | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $metaFile -Encoding UTF8

[pscustomobject]@{
    status                = "started"
    deployment_mode       = $deployMode
    role                  = $Role
    task_name             = $TaskName
    task_priority         = $taskPriority
    launcher_pid          = $launcherPid
    worker_pid            = $workerPid
    worker_parent_pid     = $meta.worker_parent_pid
    worker_started_at     = $meta.worker_started_at
    worker_priority_class = $workerPriorityClass
    mcp_url               = "http://127.0.0.1:$mcpPort/mcp"
    ready_probe           = $probeBody
    rotating_log          = $rotLog
} | ConvertTo-Json -Depth 6
