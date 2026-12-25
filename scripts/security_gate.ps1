<#
.SYNOPSIS
    Automated secret, PII, absolute-path, and external-denylist security gate for Subiculum OSS (PowerShell 5.1+).
.DESCRIPTION
    Layer 1: Runs gitleaks if installed (fail-closed when -RequireGitleaks or SUBICULUM_REQUIRE_GITLEAKS=1 is set).
    Layer 2: Built-in regex scanner for absolute local drive paths, non-RFC6598 example Tailnet IPs,
             private keys, API tokens, high-entropy hex secrets, mobile phone numbers, and national IDs.
    Layer 3: Optional out-of-repo private denylist file via -DenylistFile or $env:SUBICULUM_DENYLIST_FILE
             (never hardcode sensitive terms inside the public repository).
#>
[CmdletBinding()]
param(
    [string]$RepoRoot = "",
    [string]$DenylistFile = $env:SUBICULUM_DENYLIST_FILE,
    [switch]$RequireGitleaks
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

if (-not $RepoRoot) {
    $RepoRoot = Split-Path -Parent $PSScriptRoot
}
$RepoRoot = (Resolve-Path -LiteralPath $RepoRoot).Path
$violations = New-Object System.Collections.Generic.List[string]
$requireGl = $RequireGitleaks.IsPresent -or ($env:SUBICULUM_REQUIRE_GITLEAKS -eq "1")

# Layer 1: Gitleaks static scan (optional locally unless -RequireGitleaks is set)
$gitleaksCmd = Get-Command gitleaks -ErrorAction SilentlyContinue
if ($null -ne $gitleaksCmd) {
    & $gitleaksCmd.Source detect --source $RepoRoot --no-git --redact --exit-code 1
    if ($LASTEXITCODE -ne 0) {
        $violations.Add("[Gitleaks] Detected suspected credential or high-entropy secret")
    }
} elseif ($requireGl) {
    $violations.Add("[Gitleaks] gitleaks CLI not found while fail-closed mode (-RequireGitleaks) is active")
} else {
    Write-Warning "gitleaks CLI not detected; running built-in Layer 2/3 scanner (use -RequireGitleaks before public release)."
}

# Layer 2: Built-in generic secret / PII / local-path / non-example Tailnet IP rules
$builtinRules = [ordered]@{
    "WindowsAbsPath"    = '(?i)(?<![A-Za-z0-9_])[C-Z]:\\(?:Users|Documents and Settings|Workspaces?|Projects?|Home|Code)\\'
    "WindowsDrivePath"  = '(?i)(?<![A-Za-z0-9_])[D-Z]:\\[A-Za-z0-9_.-]+\\'
    "UnixHomeAbsPath"   = '(?<![A-Za-z0-9_])/(?:Users|home)/[A-Za-z0-9._-]+/'
    "NonExampleTailnet" = '\b100\.(?!64\.0\.0/10\b)(?!64\.0\.(?:10|20)\b)(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b'
    "PrivateKeyHeader"  = '-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----'
    "ProviderToken"     = '\b(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16})\b'
    "HighEntropyHex"    = '(?i)(?:secret|token|api[_-]?key|password)\s*[:=]\s*["''][0-9a-f]{32,}["'']'
    "ChinaMobile"       = '(?<!\d)1[3-9]\d{9}(?!\d)'
    "ChinaNationalId"   = '(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)'
}

# Load external private denylist terms (out-of-repo file only)
$denyTerms = New-Object System.Collections.Generic.List[string]
if ($DenylistFile) {
    if (-not (Test-Path -LiteralPath $DenylistFile)) {
        throw "DenylistFile does not exist: $DenylistFile"
    }
    foreach ($rawLine in (Get-Content -LiteralPath $DenylistFile -Encoding UTF8)) {
        $trimmed = $rawLine.Trim()
        if ($trimmed -and -not $trimmed.StartsWith("#")) {
            $denyTerms.Add($trimmed)
        }
    }
}

$excludedDirs = @(
    '.git', '__pycache__', '.pytest_cache', '.ruff_cache',
    '.venv', 'venv', 'dist', 'build', 'node_modules', 'model-cache', 'data', 'logs'
)
$excludedExts = @('.pyc', '.pyo', '.png', '.jpg', '.jpeg', '.gif', '.ico', '.woff', '.woff2', '.onnx', '.db', '.db-wal', '.db-shm')

function Get-ScopedFiles {
    param([string]$RootPath)
    $result = New-Object System.Collections.Generic.List[System.IO.FileInfo]
    $queue = New-Object System.Collections.Generic.Queue[string]
    $queue.Enqueue($RootPath)
    while ($queue.Count -gt 0) {
        $dir = $queue.Dequeue()
        foreach ($entry in (Get-ChildItem -LiteralPath $dir -Force -ErrorAction SilentlyContinue)) {
            if (($entry.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
                continue
            }
            if ($entry.PSIsContainer) {
                $name = $entry.Name
                if ($excludedDirs -contains $name -or $name.EndsWith('.egg-info')) {
                    continue
                }
                if ($entry.FullName -match '\\bench\\work(\\|$)') {
                    continue
                }
                $queue.Enqueue($entry.FullName)
            } else {
                if ($excludedExts -contains $entry.Extension.ToLowerInvariant()) {
                    continue
                }
                $result.Add($entry)
            }
        }
    }
    return $result
}

$selfRel = "scripts\security_gate.ps1"
$files = Get-ScopedFiles -RootPath $RepoRoot

foreach ($f in $files) {
    $rel = $f.FullName.Substring($RepoRoot.Length + 1)
    $text = Get-Content -LiteralPath $f.FullName -Raw -Encoding UTF8 -ErrorAction SilentlyContinue
    if (-not $text) { continue }

    if ($rel.ToLowerInvariant() -ne $selfRel) {
        foreach ($ruleName in $builtinRules.Keys) {
            $pattern = $builtinRules[$ruleName]
            $matches = [regex]::Matches($text, $pattern)
            foreach ($m in $matches) {
                $lineNum = ($text.Substring(0, $m.Index) -split "`n").Count
                $violations.Add("[$ruleName] ${rel}:${lineNum}")
                break
            }
        }
    }

    foreach ($term in $denyTerms) {
        if ($text.IndexOf($term, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) {
            $violations.Add("[ExternalDenylist] Matched restricted term in file: $rel")
        }
    }
}

if ($violations.Count -gt 0) {
    Write-Host ("FAIL: Security gate blocked with $($violations.Count) violation(s):") -ForegroundColor Red
    foreach ($v in $violations) {
        Write-Host "  - $v" -ForegroundColor Red
    }
    exit 1
}

Write-Host "PASS: Security gate passed with 0 violations (scanned $($files.Count) files, external terms: $($denyTerms.Count))." -ForegroundColor Green
exit 0
