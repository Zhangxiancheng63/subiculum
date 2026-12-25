<#
.SYNOPSIS
    Inspect Subiculum node health, readiness/freshness, OS priority, live CPU usage, /metrics telemetry, and status CLI.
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
    [int]$SampleCpuSec = 2
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$cfgFull = (Resolve-Path -LiteralPath $ConfigPath).Path
$pyFull = (Resolve-Path -LiteralPath $PythonExe).Path
$repoFull = (Resolve-Path -LiteralPath $RepoRoot).Path

$env:PYTHONPATH = $repoFull
$env:PYTHONUTF8 = "1"
$portsJson = & $pyFull -c "import json, sys; from pathlib import Path; from subiculum.config import load_config_file; c = load_config_file(Path(sys.argv[1])); print(json.dumps({'mcp_port': c.mcp_port, 'sync_port': c.sync_port}))" $cfgFull
if ($LASTEXITCODE -ne 0) {
    throw "Failed to load config '$cfgFull': $portsJson"
}
$cfgObj = $portsJson | ConvertFrom-Json
$mcpPort = [int]$cfgObj.mcp_port
$syncPort = [int]$cfgObj.sync_port

if (-not $TaskName) { $TaskName = "Subiculum-$Role-$mcpPort" }

$ports = @($mcpPort)
if ($Role -eq "primary") { $ports += $syncPort }
$listeners = @()
foreach ($pt in $ports) {
    foreach ($c in @(Get-NetTCPConnection -LocalPort $pt -State Listen -ErrorAction SilentlyContinue)) {
        $listeners += [pscustomobject]@{ local_address = $c.LocalAddress; local_port = $c.LocalPort; pid = $c.OwningProcess }
    }
}

$workerPid = if ($listeners.Count -gt 0) { [int]$listeners[0].pid } else { $null }
$wp = if ($workerPid) { Get-Process -Id $workerPid -ErrorAction SilentlyContinue } else { $null }
$taskObj = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
$taskState = if ($taskObj) { [string]$taskObj.State } else { "NotRegistered" }
$taskPriority = if ($taskObj) { [int]$taskObj.Settings.Priority } else { $null }
$workerPriorityClass = if ($wp) { [string]$wp.PriorityClass } else { $null }

$workerCpuBefore = if ($wp -and $null -ne $wp.CPU) { [double]$wp.CPU } else { $null }
$workerCpuDelta = $null
$workerAvgCpuPct = $null
if ($SampleCpuSec -gt 0 -and $null -ne $workerCpuBefore -and $workerPid) {
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    Start-Sleep -Seconds $SampleCpuSec
    $sw.Stop()
    $wp2 = Get-Process -Id $workerPid -ErrorAction SilentlyContinue
    if ($wp2 -and $null -ne $wp2.CPU) {
        $elapsed = [math]::Max(0.001, $sw.Elapsed.TotalSeconds)
        $workerCpuDelta = [math]::Round([math]::Max(0.0, [double]$wp2.CPU - $workerCpuBefore), 4)
        $workerAvgCpuPct = [math]::Round(($workerCpuDelta / $elapsed) * 100.0, 2)
        $wp = $wp2
    }
}

function Invoke-LoopbackJson([string]$url) {
    try {
        $req = [System.Net.HttpWebRequest]::Create($url)
        $req.Proxy = $null; $req.Timeout = 3000
        $resp = $req.GetResponse()
        $code = [int]$resp.StatusCode
        $sr = New-Object System.IO.StreamReader($resp.GetResponseStream())
        $txt = $sr.ReadToEnd(); $sr.Close(); $resp.Close()
        return [pscustomobject]@{ http_status = $code; body = ($txt | ConvertFrom-Json) }
    } catch [System.Net.WebException] {
        $code = $null
        $parsedBody = $null
        if ($_.Exception.Response) {
            try { $code = [int]$_.Exception.Response.StatusCode } catch {}
            try {
                $sr = New-Object System.IO.StreamReader($_.Exception.Response.GetResponseStream())
                $rawErr = $sr.ReadToEnd(); $sr.Close()
                if ($rawErr) { $parsedBody = $rawErr | ConvertFrom-Json }
            } catch {}
            try { $_.Exception.Response.Close() } catch {}
        }
        return [pscustomobject]@{ http_status = $code; body = $parsedBody; error = $_.Exception.Message }
    }
}

$cliStatus = (& $pyFull -m subiculum.cli.main status --config $cfgFull --json) | ConvertFrom-Json

$healthRes = Invoke-LoopbackJson "http://127.0.0.1:$mcpPort/health"
$readyRes = Invoke-LoopbackJson "http://127.0.0.1:$mcpPort/ready"
$metricsRes = Invoke-LoopbackJson "http://127.0.0.1:$mcpPort/metrics"

$diagWarnings = @()
if ($null -ne $taskPriority -and $taskPriority -gt 5) {
    $diagWarnings += "WARN_TASK_PRIORITY_NOT_NORMAL(priority=$taskPriority,expected=5)"
}
if ($workerPriorityClass -in @("BelowNormal", "Idle")) {
    $diagWarnings += "WARN_WORKER_PRIORITY_DEGRADED($workerPriorityClass)"
}
if ($null -ne $workerAvgCpuPct -and $workerAvgCpuPct -ge 10.0) {
    $diagWarnings += "WARN_HIGH_SAMPLED_CPU(${workerAvgCpuPct}%)"
}

function Get-OptionalProp($obj, [string]$name) {
    if ($null -eq $obj) { return $null }
    $p = $obj.PSObject.Properties[$name]
    if ($null -eq $p) { return $null }
    return $p.Value
}

$mBody = $null
if (
    $metricsRes -and
    (Get-OptionalProp $metricsRes 'http_status') -eq 200 -and
    $null -ne (Get-OptionalProp $metricsRes 'body')
) {
    $candBody = Get-OptionalProp $metricsRes 'body'
    if (
        $null -ne (Get-OptionalProp $candBody 'search') -and
        $null -ne (Get-OptionalProp $candBody 'sync') -and
        $null -ne (Get-OptionalProp $candBody 'cache')
    ) {
        $mBody = $candBody
    }
}

$mWarnings = Get-OptionalProp $mBody 'warnings'
if ($mWarnings) {
    foreach ($w in @($mWarnings)) {
        $wCode = Get-OptionalProp $w 'code'
        if ($wCode) {
            $diagWarnings += [string]$wCode
        }
    }
}

$mSearch = Get-OptionalProp $mBody 'search'
$mSearchTotalMs = Get-OptionalProp $mSearch 'total_ms'
$mHook = Get-OptionalProp $mBody 'hook'
$mSync = Get-OptionalProp $mBody 'sync'
$mCache = Get-OptionalProp $mBody 'cache'

$diagnostics = [pscustomobject]@{
    task_priority          = $taskPriority
    worker_priority_class  = $workerPriorityClass
    worker_cpu_s           = if ($wp -and $null -ne $wp.CPU) { [math]::Round([double]$wp.CPU, 3) } else { $null }
    worker_cpu_sample_s    = if ($SampleCpuSec -gt 0) { $SampleCpuSec } else { 0 }
    worker_cpu_delta_s     = $workerCpuDelta
    worker_avg_cpu_pct     = $workerAvgCpuPct
    metrics_available      = ($null -ne $mBody)
    search_total           = Get-OptionalProp $mSearch 'total'
    search_p95_le_ms       = Get-OptionalProp $mSearchTotalMs 'p95_le_ms'
    search_slow_count      = Get-OptionalProp $mSearch 'slow_count'
    hook_total             = Get-OptionalProp $mHook 'total'
    hook_hits              = Get-OptionalProp $mHook 'hits'
    hook_slow_count        = Get-OptionalProp $mHook 'slow_count'
    sync_poll_total        = Get-OptionalProp $mSync 'poll_total'
    sync_empty_ratio       = Get-OptionalProp $mSync 'empty_ratio'
    sync_thread_alive      = Get-OptionalProp $mSync 'thread_alive'
    sync_thread_cpu_s      = Get-OptionalProp $mSync 'thread_cpu_s'
    corpus_hash_recomputes = Get-OptionalProp $mCache 'corpus_hash_recomputes'
    corpus_hash_cache_hits = Get-OptionalProp $mCache 'corpus_hash_cache_hits'
    sync_cursor_writes     = Get-OptionalProp $mCache 'sync_cursor_writes'
    sync_cursor_skips      = Get-OptionalProp $mCache 'sync_cursor_skips'
    overlay_disk_reads     = Get-OptionalProp $mCache 'overlay_disk_reads'
    overlay_cache_hits     = Get-OptionalProp $mCache 'overlay_cache_hits'
    http_conn_reused       = Get-OptionalProp $mCache 'http_conn_reused'
    http_conn_created      = Get-OptionalProp $mCache 'http_conn_created'
    warnings               = @($diagWarnings | Select-Object -Unique)
}

[pscustomobject]@{
    role                  = $Role
    task_name             = $TaskName
    task_state            = $taskState
    task_priority         = $taskPriority
    worker_pid            = $workerPid
    process_alive         = ($null -ne $wp)
    worker_priority_class = $workerPriorityClass
    working_set_mb        = if ($wp) { [math]::Round($wp.WorkingSet64 / 1MB, 2) } else { $null }
    thread_count          = if ($wp) { $wp.Threads.Count } else { $null }
    listeners             = $listeners
    diagnostics           = $diagnostics
    health                = $healthRes
    ready                 = $readyRes
    metrics               = $metricsRes
    cli_status            = $cliStatus
} | ConvertTo-Json -Depth 10
