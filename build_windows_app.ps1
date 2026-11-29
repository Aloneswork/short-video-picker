<#
.SYNOPSIS
    Build the self-contained Windows x86_64 release bundle.

.DESCRIPTION
    Mirrors build_macos_app.sh: verifies the toolchain, runs the test suite,
    stages a clean tree, builds with PyInstaller, exercises the packaged
    executable, then publishes the folder plus a ZIP and SHA-256 checksum into
    dist.nosync.

.EXAMPLE
    .\build_windows_app.ps1

.EXAMPLE
    .\build_windows_app.ps1 -PythonBin C:\Python313\python.exe -SkipTests
#>
param(
    [string]$PythonBin = '',
    [switch]$SkipTests,
    [switch]$SkipFfmpeg,
    [switch]$UseLocalVendor
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$Root = (Resolve-Path (Join-Path $PSScriptRoot '.')).Path
Set-Location $Root

if (-not $PythonBin) {
    $venvPython = Join-Path $Root '.venv\Scripts\python.exe'
    if (Test-Path $venvPython) {
        $PythonBin = $venvPython
    } else {
        $PythonBin = (Get-Command python -ErrorAction Stop).Source
    }
}
if (-not (Test-Path $PythonBin)) {
    throw "构建已停止：未找到 Python 构建环境：$PythonBin"
}

$pyVersion = & $PythonBin -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')"
if ($pyVersion.Trim() -ne '3.13') {
    throw "构建已停止：当前依赖要求 Python 3.13，实际为 $($pyVersion.Trim())。"
}
$pyArch = & $PythonBin -c "import platform; print(platform.machine())"
if ($pyArch.Trim().ToLower() -notin @('amd64', 'x86_64')) {
    throw "构建已停止：需要 64 位 x86 Python，实际为 $($pyArch.Trim())。"
}

& $PythonBin -c "import PyInstaller, PIL, webview, websocket, bottle, proxy_tools, clr" 2>$null
if ($LASTEXITCODE -ne 0) {
    throw "构建已停止：构建环境不完整。请先运行：$PythonBin -m pip install -r requirements-windows.txt"
}

$VERSION = (& $PythonBin -c "import json; print(json.load(open('version.json', encoding='utf-8'))['version'])").Trim()
$BUILD_NUMBER = (& $PythonBin -c "import json; print(json.load(open('version.json', encoding='utf-8'))['build'])").Trim()
$DIST = Join-Path $Root 'dist.nosync'
$FINAL_DIR = Join-Path $DIST '视频资源整理'
$ARCHIVE_NAME = "short-video-picker-v$VERSION-windows-x64.zip"
$ARCHIVE = Join-Path $DIST $ARCHIVE_NAME
$CHECKSUM = Join-Path $DIST 'SHA256SUMS.txt'

$StagingRoot = Join-Path $Root '.build-staging.nosync'
$RuntimeVendor = Join-Path $StagingRoot 'runtime-vendor'
$StagingDist = Join-Path $StagingRoot 'dist'
$StagingWork = Join-Path $StagingRoot 'work'
$ReleaseLicenses = Join-Path $StagingRoot 'release-licenses'
$VersionFile = Join-Path $StagingRoot 'version_info.txt'

# A running copy locks the executable and the bundled DLLs on Windows.
$running = Get-Process -Name '视频资源整理' -ErrorAction SilentlyContinue
if ($running) {
    throw '构建已停止：请先退出正在运行的“视频资源整理”，再重新构建。'
}

if (-not $SkipTests) {
    Write-Output '运行测试……'
    & $PythonBin -m pytest -q -p no:cacheprovider
    if ($LASTEXITCODE -ne 0) { throw '构建已停止：测试未通过。' }
    $nodeCmd = Get-Command node -ErrorAction SilentlyContinue
    if ($nodeCmd) {
        & $nodeCmd.Source --check assets/app-core.js assets/app.js assets/plugin.js
        if ($LASTEXITCODE -ne 0) { throw '构建已停止：前端 JS 语法检查未通过。' }
        & $nodeCmd.Source --test tests/test_hover_preview.mjs tests/test_selection_stream.mjs
        if ($LASTEXITCODE -ne 0) { throw '构建已停止：前端 JS 测试未通过。' }
    }
}

& $PythonBin scripts/sync_release_metadata.py --check
if ($LASTEXITCODE -ne 0) { throw '构建已停止：发行元数据与 version.json 不一致。' }

# 开发运行、测试或探针都可能留下缓存；发布构建前先清理源码树，
# 再由 check_source_clean.ps1 作最终门禁。
$cacheExclusions = '\\(\.git|\.venv|\.venv-public\.nosync|venv|vendor|dist\.nosync|\.build-staging\.nosync)\\|/(\.git|\.venv|venv|vendor|dist\.nosync)/'
Get-ChildItem -LiteralPath $Root -Recurse -Directory -Force -ErrorAction SilentlyContinue |
    Where-Object { ($_.Name -in @('__pycache__', '.pytest_cache')) -and $_.FullName -notmatch $cacheExclusions } |
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
Get-ChildItem -LiteralPath $Root -Recurse -File -Force -ErrorAction SilentlyContinue |
    Where-Object { ($_.Extension -in @('.pyc', '.pyo')) -and $_.FullName -notmatch $cacheExclusions } |
    Remove-Item -Force -ErrorAction SilentlyContinue

& (Join-Path $Root 'scripts\check_source_clean.ps1')
if ($LASTEXITCODE -ne 0) { throw '构建已停止：源码目录不洁净。' }

if (Test-Path $StagingRoot) { Remove-Item -LiteralPath $StagingRoot -Recurse -Force }
New-Item -ItemType Directory -Path $RuntimeVendor, $StagingDist, $StagingWork -Force | Out-Null

& $PythonBin scripts/collect_release_licenses.py --output $ReleaseLicenses
if ($LASTEXITCODE -ne 0) { throw '构建已停止：第三方许可收集失败。' }

# 封面首帧需要解码器；默认下载固定版本并校验 SHA-256，失败只降级不阻断构建。
$FfmpegVersion = (& $PythonBin -c "import sys; sys.path.insert(0, 'scripts'); import fetch_windows_ffmpeg as m; print(m.FFMPEG_VERSION)").Trim()
$FfmpegBinary = Join-Path $Root 'vendor\ffmpeg\bin\ffmpeg.exe'
if (-not $SkipFfmpeg) {
    & $PythonBin scripts/fetch_windows_ffmpeg.py
    if ($LASTEXITCODE -ne 0) {
        Write-Warning 'ffmpeg 获取失败：本次构建不包含视频封面首帧能力。'
    }
}
if (Test-Path $FfmpegBinary) {
    $FfmpegLicense = Join-Path $Root 'vendor\ffmpeg\LICENSE.txt'
    if (Test-Path $FfmpegLicense) {
        Copy-Item -LiteralPath $FfmpegLicense -Destination (Join-Path $ReleaseLicenses "ffmpeg-$FfmpegVersion-GPLv3-LICENSE.txt") -Force
    }
    Write-Output "bundling ffmpeg: $FfmpegBinary"
} else {
    Write-Warning '构建不包含 ffmpeg：无公开封面的视频不会生成首帧预览。'
}

& $PythonBin scripts/windows_version_file.py --output $VersionFile
if ($LASTEXITCODE -ne 0) { throw '构建已停止：Windows 版本资源生成失败。' }

if ($UseLocalVendor -and (Test-Path (Join-Path $Root 'vendor\webview'))) {
    Copy-Item -Path (Join-Path $Root 'vendor\*') -Destination $RuntimeVendor -Recurse -Force
}

$env:SHORT_VIDEO_PICKER_ROOT = $Root
$env:SHORT_VIDEO_PICKER_VENDOR = $RuntimeVendor
$env:SHORT_VIDEO_PICKER_LICENSES = $ReleaseLicenses
$env:SHORT_VIDEO_PICKER_VERSION_FILE = $VersionFile
$env:PYINSTALLER_CONFIG_DIR = Join-Path $StagingRoot 'pyinstaller-config'
$env:PYTHONDONTWRITEBYTECODE = '1'
$env:PYTHONNOUSERSITE = '1'

Write-Output '运行 PyInstaller……'
& $PythonBin -m PyInstaller --clean --noconfirm --distpath $StagingDist --workpath $StagingWork (Join-Path $Root 'short_video_picker_windows.spec')
if ($LASTEXITCODE -ne 0) { throw '构建已停止：PyInstaller 构建失败。' }

$StagingApp = Join-Path $StagingDist '视频资源整理'
if (-not (Test-Path (Join-Path $StagingApp '视频资源整理.exe'))) {
    throw '构建已停止：PyInstaller 未生成可执行文件。'
}

& $PythonBin scripts/verify_windows_build.py --dist $StagingApp --work (Join-Path $StagingRoot 'verify')
if ($LASTEXITCODE -ne 0) { throw '构建已停止：打包产物自检未通过。' }

New-Item -ItemType Directory -Path $DIST -Force | Out-Null
if (Test-Path $FINAL_DIR) { Remove-Item -LiteralPath $FINAL_DIR -Recurse -Force }
Copy-Item -LiteralPath $StagingApp -Destination $FINAL_DIR -Recurse -Force

foreach ($stale in @($ARCHIVE, $CHECKSUM)) {
    if (Test-Path $stale) { Remove-Item -LiteralPath $stale -Force }
}

Compress-Archive -Path $FINAL_DIR -DestinationPath $ARCHIVE -CompressionLevel Optimal -Force

$hash = (Get-FileHash -LiteralPath $ARCHIVE -Algorithm SHA256).Hash.ToLower()
# UTF-8 without BOM: the archive name contains Chinese characters and checksum
# consumers (sha256sum, GitHub verification scripts) must see a clean first line.
[System.IO.File]::WriteAllText(
    $CHECKSUM,
    "$hash  $ARCHIVE_NAME`n",
    (New-Object System.Text.UTF8Encoding($false))
)

$verifyDir = Join-Path $StagingRoot 'zip-verify'
Expand-Archive -LiteralPath $ARCHIVE -DestinationPath $verifyDir -Force
$verifyAppDir = Join-Path $verifyDir '视频资源整理'
if (-not (Test-Path (Join-Path $verifyAppDir '视频资源整理.exe'))) {
    throw '发布已停止：ZIP 中没有检测到顶层目录与可执行文件。'
}
# PyInstaller 6 stores payload files in _internal; accept a flat layout too.
$payloadDir = if (Test-Path (Join-Path $verifyAppDir '_internal')) { Join-Path $verifyAppDir '_internal' } else { $verifyAppDir }
foreach ($required in @('LICENSE', 'THIRD_PARTY_NOTICES.md', 'THIRD_PARTY_LICENSES\README.txt', 'index.html', 'assets\app.css', 'assets\app-core.js', 'assets\app.js', 'assets\plugin.js')) {
    if (-not (Test-Path (Join-Path $payloadDir $required))) {
        throw "发布已停止：ZIP 中没有检测到 $required。"
    }
}

Remove-Item -LiteralPath $StagingRoot -Recurse -Force

Write-Output "应用：$FINAL_DIR"
Write-Output "压缩包：$ARCHIVE"
Write-Output "校验值：$CHECKSUM"
Write-Output "版本：v$VERSION（Build $BUILD_NUMBER）"
