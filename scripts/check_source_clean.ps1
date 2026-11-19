<#
.SYNOPSIS
    Verify the source tree has no caches, bytecode or editor leftovers.

.DESCRIPTION
    Windows counterpart of scripts/check_source_clean.sh. The release build
    refuses to package a tree that still contains development artifacts.
#>
$ErrorActionPreference = 'Stop'

$Root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$Excluded = @(
    '.git',
    '.venv',
    '.venv-public.nosync',
    'venv',
    'vendor',
    'dist.nosync',
    '.build-staging.nosync',
    'node_modules'
)

function Test-Excluded {
    param([string]$Path)
    $relative = $Path.Substring($Root.Length).TrimStart('\', '/')
    foreach ($name in $Excluded) {
        if ($relative -eq $name -or $relative.StartsWith("$name\") -or $relative.StartsWith("$name/")) {
            return $true
        }
    }
    return $false
}

$offenders = New-Object System.Collections.Generic.List[string]

Get-ChildItem -LiteralPath $Root -Recurse -Directory -Force -ErrorAction SilentlyContinue | ForEach-Object {
    if (Test-Excluded $_.FullName) { return }
    if ($_.Name -eq '__pycache__' -or $_.Name -eq '.pytest_cache') {
        $offenders.Add($_.FullName)
    }
}

Get-ChildItem -LiteralPath $Root -Recurse -File -Force -ErrorAction SilentlyContinue | ForEach-Object {
    if (Test-Excluded $_.FullName) { return }
    if ($_.Extension -in @('.pyc', '.pyo') -or $_.Name -eq '.DS_Store') {
        $offenders.Add($_.FullName)
    }
}

if ($offenders.Count -gt 0) {
    Write-Error ("源码目录包含缓存或编辑器残留，请清理后再发布：" + [Environment]::NewLine + ($offenders -join [Environment]::NewLine))
    exit 1
}

Write-Output '源码洁净度检查通过。'
