<#
T-016: read-only Windows ACL verification.

Prints only icacls output (account names and rights), never file contents.
Exits 0 when every existing target is restricted to the expected account
with no inherited entries; exits 1 on any unexpected ACE, exit 2 on bad input.

Example:
  powershell -ExecutionPolicy Bypass -File scripts\verify_windows_acl.ps1 -Account 'SAANA\pc'
  powershell -ExecutionPolicy Bypass -File scripts\verify_windows_acl.ps1 -Extra 'C:\backups\copier'
#>
param(
    [string]$DataDir,
    [string]$Account,
    [string[]]$Extra = @()
)

$ErrorActionPreference = 'Stop'

if ([string]::IsNullOrWhiteSpace($DataDir)) {
    $DataDir = Join-Path (Split-Path -Parent $PSScriptRoot) 'data'
}
$DataDir = [System.IO.Path]::GetFullPath($DataDir)

if ([string]::IsNullOrWhiteSpace($Account)) {
    if ($env:COPIER_ACL_ACCOUNT) {
        $Account = $env:COPIER_ACL_ACCOUNT
    } elseif ($env:USERDOMAIN -and $env:USERNAME) {
        $Account = "$($env:USERDOMAIN)\$($env:USERNAME)"
    } else {
        Write-Error 'No ACL account: pass -Account or set COPIER_ACL_ACCOUNT.'
        exit 2
    }
}

$targets = @(
    (Join-Path $DataDir 'secret.key'),
    (Join-Path $DataDir 'sessions'),
    (Join-Path $DataDir 'copier.db'),
    (Join-Path $DataDir 'copier.db-wal'),
    (Join-Path $DataDir 'copier.db-shm'),
    (Join-Path $DataDir 'backups')
) + $Extra

$required = @(
    (Join-Path $DataDir 'secret.key'),
    (Join-Path $DataDir 'sessions'),
    (Join-Path $DataDir 'copier.db')
)

$expectedPattern = [regex]::Escape($Account)
$failed = $false
$seen = @{}

Write-Output "ACL verification account: $Account"
foreach ($target in $targets) {
    if ($seen.ContainsKey($target)) { continue }
    $seen[$target] = $true

    if (-not (Test-Path -LiteralPath $target)) {
        if ($required -contains $target) {
            Write-Output "FAIL (required path missing): $target"
            $failed = $true
        } else {
            Write-Output "SKIP (missing): $target"
        }
        continue
    }

    Write-Output "== $target =="
    $raw = & icacls $target 2>&1
    $code = $LASTEXITCODE
    $lines = @($raw | ForEach-Object { $_.ToString() })
    foreach ($line in $lines) { Write-Output $line }

    if ($code -ne 0) {
        Write-Output "FAIL: icacls exited with $code for $target"
        $failed = $true
        continue
    }

    $aceLines = @($lines | Where-Object { $_ -match ':\(' })
    if ($aceLines.Count -eq 0) {
        Write-Output "FAIL: no ACL entries found for $target"
        $failed = $true
        continue
    }

    $foundExpected = $false
    foreach ($ace in $aceLines) {
        if ($ace -match $expectedPattern) { $foundExpected = $true }
        if (($ace -notmatch $expectedPattern) -or ($ace -match '\(I\)')) {
            Write-Output "UNEXPECTED ACE: $($ace.Trim())"
            $failed = $true
        }
    }
    if (-not $foundExpected) {
        Write-Output "FAIL: expected account not found for $target"
        $failed = $true
    }
}

if ($failed) {
    Write-Output 'ACL verification FAILED.'
    exit 1
}
Write-Output 'ACL verification PASSED.'
exit 0
