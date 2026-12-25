<#
.SYNOPSIS
    Stop Subiculum safely on Windows (with strict metadata verification and optional reversible Markdown export).
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("primary", "replica")]
    [string]$Role,

    [Parameter(Mandatory = $true)]
    [string]$ConfigPath,

    [string]$PythonExe = "",
    [string]$RepoRoot = "",
    [string]$ExportRollbackDir = "",
    [string]$ExportProject = "default",
    [int]$ExportSinceSeq = 0,
    [string]$TaskName = "",
    [switch]$UnregisterTask
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

function Read-BasicConfigFields([string]$path) {
    $raw = Get-Content -LiteralPath $path -Raw -Encoding UTF8
    if ($path.ToLowerInvariant().EndsWith(".toml")) {
        $dataDir = ""
        $mcpPort = 18765
        $syncPort = 18766
        if ($raw -match '(?m)^\s*data_dir\s*=\s*"([^"]+)"') { $dataDir = $Matches[1] }
        elseif ($raw -match "(?m)^\s*data_dir\s*=\s*'([^']+)'") { $dataDir = $Matches[1] }
        if ($raw -match '(?m)^\s*mcp_port\s*=\s*(\d+)') { $mcpPort = [int]$Matches[1] }
        if ($raw -match '(?m)^\s*sync_port\s*=\s*(\d+)') { $syncPort = [int]$Matches[1] }
        if (-not $dataDir) { throw "Missing data_dir in TOML config: $path" }
        return [pscustomobject]@{ data_dir = $dataDir; mcp_port = $mcpPort; sync_port = $syncPort }
    }
    $obj = $raw | ConvertFrom-Json
    return [pscustomobject]@{
        data_dir  = [string]$obj.data_dir
        mcp_port  = if ($null -ne $obj.mcp_port) { [int]$obj.mcp_port } else { 18765 }
        sync_port = if ($null -ne $obj.sync_port) { [int]$obj.sync_port } else { 18766 }
    }
}

$cfgFull = (Resolve-Path -LiteralPath $ConfigPath).Path
$cfgObj = Read-BasicConfigFields $cfgFull
$dataDir = [string]$cfgObj.data_dir
$mcpPort = [int]$cfgObj.mcp_port
$syncPort = [int]$cfgObj.sync_port

if (-not $TaskName) {
    $TaskName = "Subiculum-$Role-$mcpPort"
}

$stoppedPids = @()
$rejectedPids = @()
$runnerScriptFull = Join-Path (Join-Path $dataDir "logs") "run-subiculum-$Role.ps1"
$cfgEsc = [regex]::Escape($cfgFull)
$runnerEsc = [regex]::Escape($runnerScriptFull)
$cfgArgPattern = "(?i)(?:^|\s)--config(?:\s+|=)(?:`"$cfgEsc`"|'$cfgEsc'|$cfgEsc)(?=\s|$)"
$runnerArgPattern = "(?i)(?:^|\s)-File\s+(?:`"$runnerEsc`"|'$runnerEsc'|$runnerEsc)(?=\s|$)"

function Test-StartTimeMatch([int]$targetPid, [string]$expectedIso) {
    if (-not $expectedIso) { return $true }
    $proc = Get-Process -Id $targetPid -ErrorAction SilentlyContinue
    if ($null -eq $proc) { return $false }
    try {
        $expUtc = [DateTime]::Parse($expectedIso).ToUniversalTime()
        $actUtc = $proc.StartTime.ToUniversalTime()
        return ([Math]::Abs(($actUtc - $expUtc).TotalSeconds) -le 2.0)
    } catch {
        return $false
    }
}

function Stop-VerifiedSubiculumPid([int]$targetPid, [string]$expectedStartedAt = "", [int]$expectedParentPid = 0) {
    if ($targetPid -le 0 -or ($stoppedPids -contains $targetPid) -or ($rejectedPids -contains $targetPid)) { return }
    $cim = Get-CimInstance Win32_Process -Filter "ProcessId = $targetPid" -ErrorAction SilentlyContinue
    if ($null -eq $cim) { return }
    $cmdLine = [string]$cim.CommandLine
    $isWorker = ($cmdLine -match '(?i)\bsubiculum\.cli\.main\b') -and ($cmdLine -match $cfgArgPattern)
    $isRunner = ($cmdLine -match $runnerArgPattern)
    if (-not ($isWorker -or $isRunner)) {
        $script:rejectedPids += $targetPid
        return
    }
    if ($expectedStartedAt -and -not (Test-StartTimeMatch -targetPid $targetPid -expectedIso $expectedStartedAt)) {
        $script:rejectedPids += $targetPid
        return
    }
    if ($expectedParentPid -gt 0 -and ([int]$cim.ParentProcessId -ne $expectedParentPid)) {
        $script:rejectedPids += $targetPid
        return
    }
    $children = @(Get-CimInstance Win32_Process -Filter "ParentProcessId = $targetPid" -ErrorAction SilentlyContinue)
    foreach ($ch in $children) {
        Stop-VerifiedSubiculumPid -targetPid ([int]$ch.ProcessId) -expectedParentPid $targetPid
    }
    Stop-Process -Id $targetPid -Force -ErrorAction SilentlyContinue
    $script:stoppedPids += $targetPid
}

$metaFile = Join-Path $dataDir "subiculum-$Role.meta.json"
$metaExists = Test-Path -LiteralPath $metaFile
$metaObj = $null
$metaCorrupt = $false
$metaWorkerPid = 0
$metaLauncherPid = 0
$expWStart = ""
$expWParent = 0
$expLStart = ""

function Try-ParsePositivePid([object]$rawVal, [ref]$outPid) {
    $outPid.Value = 0
    if ($null -eq $rawVal) { return $true }
    if ($rawVal -is [bool] -or $rawVal -is [System.Array]) { return $false }
    if ($rawVal -is [System.Collections.IEnumerable] -and -not ($rawVal -is [string])) { return $false }
    if (-not ($rawVal -is [int] -or $rawVal -is [long] -or $rawVal -is [string])) { return $false }
    $s = ([string]$rawVal).Trim()
    if (-not $s -or ($s -notmatch '^\d+$')) { return $false }
    $n = [int]$s
    if ($n -le 0) { return $false }
    $outPid.Value = $n
    return $true
}

function Try-ParseOptionalIsoString([object]$rawVal, [ref]$outStr) {
    $outStr.Value = ""
    if ($null -eq $rawVal) { return $true }
    if ($rawVal -is [bool] -or $rawVal -is [System.Array] -or -not ($rawVal -is [string])) { return $false }
    $s = $rawVal.Trim()
    if (-not $s) { return $false }
    try {
        [void][DateTime]::Parse($s)
        $outStr.Value = $s
        return $true
    } catch {
        return $false
    }
}

# Validate ALL metadata fields strictly BEFORE stopping any scheduled task or process (zero side effects on corrupt metadata)
if ($metaExists) {
    try {
        $metaObj = Get-Content -LiteralPath $metaFile -Raw | ConvertFrom-Json
        if ($null -eq $metaObj -or -not ($metaObj -is [PSCustomObject])) {
            $metaCorrupt = $true
        } else {
            # Access .Value directly on PSPropertyInfo (avoid PowerShell pipeline array unwrapping of [111] / [])
            $pW = $metaObj.PSObject.Properties['worker_pid']
            $pL = $metaObj.PSObject.Properties['launcher_pid']
            $pP = $metaObj.PSObject.Properties['worker_parent_pid']
            $pWS = $metaObj.PSObject.Properties['worker_started_at']
            $pLS = $metaObj.PSObject.Properties['launcher_started_at']
            $pCfg = $metaObj.PSObject.Properties['config_path']
            $okW = if ($null -ne $pW) { Try-ParsePositivePid -rawVal $pW.Value -outPid ([ref]$metaWorkerPid) } else { $true }
            $okL = if ($null -ne $pL) { Try-ParsePositivePid -rawVal $pL.Value -outPid ([ref]$metaLauncherPid) } else { $true }
            $okP = if ($null -ne $pP) { Try-ParsePositivePid -rawVal $pP.Value -outPid ([ref]$expWParent) } else { $true }
            $okWS = if ($null -ne $pWS) { Try-ParseOptionalIsoString -rawVal $pWS.Value -outStr ([ref]$expWStart) } else { $true }
            $okLS = if ($null -ne $pLS) { Try-ParseOptionalIsoString -rawVal $pLS.Value -outStr ([ref]$expLStart) } else { $true }
            $okCfg = if ($null -eq $pCfg -or $null -eq $pCfg.Value) { $true } else {
                ($pCfg.Value -is [string]) -and (-not ($pCfg.Value -is [System.Array])) -and ($pCfg.Value.Trim().ToLowerInvariant() -eq $cfgFull.ToLowerInvariant())
            }
            if (-not ($okW -and $okL -and $okP -and $okWS -and $okLS -and $okCfg) -or ($metaWorkerPid -le 0 -and $metaLauncherPid -le 0)) {
                $metaCorrupt = $true
            }
        }
    } catch {
        $metaCorrupt = $true
    }
}

$ports = @($mcpPort)
if ($Role -eq "primary") { $ports += $syncPort }

if (-not $metaCorrupt) {
    $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($task) {
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        if ($UnregisterTask) {
            Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
        }
    }

    if ($metaExists) {
        if ($metaWorkerPid -gt 0) {
            Stop-VerifiedSubiculumPid -targetPid $metaWorkerPid -expectedStartedAt $expWStart -expectedParentPid $expWParent
        }
        if ($metaLauncherPid -gt 0) {
            Stop-VerifiedSubiculumPid -targetPid $metaLauncherPid -expectedStartedAt $expLStart
        }
    }

    foreach ($p in $ports) {
        foreach ($c in @(Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue)) {
            $ownerPid = [int]$c.OwningProcess
            if ($ownerPid -le 0) { continue }
            if ($metaExists) {
                if ($metaWorkerPid -gt 0 -and ($ownerPid -eq $metaWorkerPid)) {
                    Stop-VerifiedSubiculumPid -targetPid $ownerPid -expectedStartedAt $expWStart -expectedParentPid $expWParent
                } elseif ($metaLauncherPid -gt 0 -and ($ownerPid -eq $metaLauncherPid)) {
                    Stop-VerifiedSubiculumPid -targetPid $ownerPid -expectedStartedAt $expLStart
                } else {
                    # Meta recorded a different worker/launcher PID: refuse unverified fallback kill
                    $script:rejectedPids += $ownerPid
                }
            } else {
                Stop-VerifiedSubiculumPid -targetPid $ownerPid
            }
        }
    }

    Start-Sleep -Milliseconds 700
    if ($metaExists -and ($rejectedPids.Count -eq 0)) {
        Remove-Item -LiteralPath $metaFile -Force -ErrorAction SilentlyContinue
    }
} else {
    foreach ($p in $ports) {
        foreach ($c in @(Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue)) {
            if ([int]$c.OwningProcess -gt 0) { $script:rejectedPids += [int]$c.OwningProcess }
        }
    }
}

$exportManifest = $null
if ($ExportRollbackDir -and (-not $metaCorrupt) -and ($rejectedPids.Count -eq 0)) {
    if (-not $PythonExe -or -not $RepoRoot) {
        throw "-ExportRollbackDir requires -PythonExe and -RepoRoot"
    }
    $env:PYTHONPATH = (Resolve-Path -LiteralPath $RepoRoot).Path
    $env:PYTHONUTF8 = "1"
    if ($ExportSinceSeq -gt 0) {
        Write-Warning "-ExportSinceSeq is ignored by 'subiculum export'; exporting full project '$ExportProject'."
    }
    $expRaw = & $PythonExe -m subiculum.cli.main export --project $ExportProject --to $ExportRollbackDir --format markdown --config $cfgFull --json
    if ($LASTEXITCODE -ne 0) { throw "Rollback export failed" }
    $exportManifest = $expRaw | ConvertFrom-Json
}

$taskRemaining = (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) -ne $null
$remaining = @()
foreach ($p in $ports) {
    foreach ($c in @(Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue)) {
        $remaining += [pscustomobject]@{ local_address = $c.LocalAddress; local_port = $c.LocalPort; pid = $c.OwningProcess }
    }
}

$stopFailed = ($remaining.Count -gt 0) -or ($UnregisterTask -and $taskRemaining) -or $metaCorrupt -or ($rejectedPids.Count -gt 0)
$statusLabel = if (-not $stopFailed) {
    "stopped"
} elseif ($metaCorrupt -or $rejectedPids.Count -gt 0) {
    "failed_unverified_metadata"
} else {
    "failed_still_listening"
}
$outObj = [pscustomobject]@{
    status                = $statusLabel
    role                  = $Role
    task_name             = $TaskName
    task_still_registered = $taskRemaining
    meta_corrupt          = $metaCorrupt
    rejected_pids         = $rejectedPids
    stopped_pids          = $stoppedPids
    remaining_listeners   = $remaining
    rollback_export       = $exportManifest
}
$outObj | ConvertTo-Json -Depth 6
if ($stopFailed) {
    throw "stop-subiculum.ps1 failed ($statusLabel) for '$TaskName'"
}
