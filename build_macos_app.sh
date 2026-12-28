#!/bin/zsh
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT"
if [[ -z "${PYTHON_BIN:-}" ]]; then
  if [[ -x "$ROOT/.venv/bin/python" ]]; then
    PYTHON_BIN="$ROOT/.venv/bin/python"
  else
    PYTHON_BIN="$(command -v python3 || true)"
  fi
fi
SIGN_IDENTITY="${SIGN_IDENTITY:--}"
NOTARY_PROFILE="${NOTARY_PROFILE:-}"
USE_LOCAL_VENDOR="${USE_LOCAL_VENDOR:-0}"
SKIP_TESTS="${SKIP_TESTS:-0}"
INSTALL_TO_APPLICATIONS="${INSTALL_TO_APPLICATIONS:-1}"
APPLICATIONS_APP="/Applications/视频资源整理.app"
DIST="$ROOT/dist.nosync"
FINAL_APP="$DIST/视频资源整理.app"
STAGING_ROOT="$ROOT/.build-staging.nosync"
RUNTIME_VENDOR="$STAGING_ROOT/runtime-vendor"
STAGING_DIST="$STAGING_ROOT/dist"
STAGING_WORK="$STAGING_ROOT/work"
RELEASE_LICENSES="$STAGING_ROOT/release-licenses"
STAGING_ARCHIVE="$STAGING_ROOT/release.zip"
STAGING_CHECKSUM="$STAGING_ROOT/SHA256SUMS.txt"

if [[ ! -x "$PYTHON_BIN" ]]; then
  echo "构建已停止：未找到 Python 3.13 构建环境：$PYTHON_BIN" >&2
  exit 2
fi
PYTHON_VERSION="$($PYTHON_BIN -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
if [[ "$PYTHON_VERSION" != "3.13" ]]; then
  echo "构建已停止：当前依赖要求 Python 3.13，实际为 $PYTHON_VERSION。" >&2
  exit 2
fi
if ! "$PYTHON_BIN" -c 'import PyInstaller, PIL, webview, websocket, bottle, proxy_tools, objc, AppKit, Quartz, WebKit, Security, UniformTypeIdentifiers' >/dev/null 2>&1 && [[ ! -d "$ROOT/vendor/webview" ]]; then
  echo "构建已停止：构建环境不完整。请先运行：$PYTHON_BIN -m pip install -r requirements-macos.txt" >&2
  exit 2
fi

VERSION="$($PYTHON_BIN -c 'import json; print(json.load(open("version.json", encoding="utf-8"))["version"])')"
BUILD_NUMBER="$($PYTHON_BIN -c 'import json; print(json.load(open("version.json", encoding="utf-8"))["build"])')"
ARCHIVE_NAME="视频资源整理-v${VERSION}-macOS-arm64.zip"
ARCHIVE="$DIST/$ARCHIVE_NAME"
CHECKSUM="$DIST/SHA256SUMS.txt"

if /usr/bin/pgrep -f "$FINAL_APP/Contents/MacOS/视频资源整理" >/dev/null 2>&1 || /usr/bin/pgrep -f "$APPLICATIONS_APP/Contents/MacOS/视频资源整理" >/dev/null 2>&1; then
  echo "构建已停止：请先退出正在运行的“视频资源整理”，再重新构建。" >&2
  exit 2
fi
clean_source_tree() {
  find "$ROOT" -path "$ROOT/.git" -prune -o \
    -path "$ROOT/.venv" -prune -o -path "$ROOT/.venv-public.nosync" -prune -o \
    -path "$ROOT/venv" -prune -o -path "$ROOT/vendor" -prune -o \
    -path "$ROOT/dist.nosync" -prune -o -path "$ROOT/.build-staging.nosync" -prune -o \
    -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null
  find "$ROOT" -path "$ROOT/.git" -prune -o \
    -path "$ROOT/.venv" -prune -o -path "$ROOT/.venv-public.nosync" -prune -o \
    -path "$ROOT/venv" -prune -o -path "$ROOT/vendor" -prune -o \
    -path "$ROOT/dist.nosync" -prune -o -path "$ROOT/.build-staging.nosync" -prune -o \
    -type f \( -name '*.pyc' -o -name '*.pyo' -o -name '.DS_Store' \) -delete 2>/dev/null
}
# 先清理 Finder 残留，避免源码洁净度单元测试被 .DS_Store 误伤。
clean_source_tree
if [[ "$SKIP_TESTS" != "1" ]]; then
  TEST_PYTHONPATH="${PYTHONPATH:-}"
  if [[ "$USE_LOCAL_VENDOR" == "1" && -d "$ROOT/vendor/webview" ]]; then
    TEST_PYTHONPATH="$ROOT/vendor${TEST_PYTHONPATH:+:$TEST_PYTHONPATH}"
  fi
  PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$TEST_PYTHONPATH" "$PYTHON_BIN" -m pytest -q -p no:cacheprovider
  if command -v node >/dev/null 2>&1; then
    for js_file in "$ROOT/assets/app-core.js" "$ROOT/assets/app.js" "$ROOT/assets/plugin.js"; do
      node --check "$js_file"
    done
    node --test "$ROOT/tests/test_hover_preview.mjs" "$ROOT/tests/test_selection_stream.mjs"
  fi
fi
# 测试、探针或 Finder 都可能留下缓存与残留；发布构建前再次清理源码树，
# 再由 check_source_clean.sh 作最终门禁。
clean_source_tree
"$ROOT/scripts/check_source_clean.sh"
"$PYTHON_BIN" "$ROOT/scripts/sync_release_metadata.py" --check
if [[ "$STAGING_ROOT" != "$ROOT/.build-staging.nosync" || -L "$STAGING_ROOT" ]]; then
  echo "构建已停止：暂存目录校验失败。" >&2
  exit 2
fi

rm -rf -- "$STAGING_ROOT"
mkdir -p "$RUNTIME_VENDOR" "$STAGING_DIST" "$STAGING_WORK"
"$PYTHON_BIN" "$ROOT/scripts/collect_release_licenses.py" --output "$RELEASE_LICENSES"
if [[ "$USE_LOCAL_VENDOR" == "1" && -d "$ROOT/vendor/webview" ]]; then
  /usr/bin/rsync -a \
    --exclude 'PIL' \
    --exclude 'pillow-*.dist-info' \
    --exclude '__pycache__' \
    --exclude '*.pyc' \
    --exclude 'tests' \
    --exclude 'test' \
    --exclude 'bin' \
    "$ROOT/vendor/" "$RUNTIME_VENDOR/"
fi

PYTHONPATH="$RUNTIME_VENDOR" "$PYTHON_BIN" -c \
  'import PIL, webview, objc, AppKit, Quartz, WebKit, Security, UniformTypeIdentifiers, websocket, bottle, proxy_tools'

SHORT_VIDEO_PICKER_ROOT="$ROOT" \
SHORT_VIDEO_PICKER_VENDOR="$RUNTIME_VENDOR" \
SHORT_VIDEO_PICKER_LICENSES="$RELEASE_LICENSES" \
PYINSTALLER_CONFIG_DIR="$STAGING_ROOT/pyinstaller-config" \
PYTHONDONTWRITEBYTECODE=1 \
PYTHONNOUSERSITE=1 \
"$PYTHON_BIN" -m PyInstaller \
  --clean \
  --noconfirm \
  --distpath "$STAGING_DIST" \
  --workpath "$STAGING_WORK" \
  "$ROOT/short_video_picker.spec"

STAGING_APP="$STAGING_DIST/视频资源整理.app"
STAGING_EXECUTABLE="$STAGING_APP/Contents/MacOS/视频资源整理"
if [[ ! -x "$STAGING_EXECUTABLE" ]]; then
  echo "构建已停止：PyInstaller 未生成可执行应用。" >&2
  exit 3
fi

/usr/libexec/PlistBuddy -c "Set :CFBundleShortVersionString $VERSION" "$STAGING_APP/Contents/Info.plist"
/usr/libexec/PlistBuddy -c "Set :CFBundleVersion $BUILD_NUMBER" "$STAGING_APP/Contents/Info.plist"
/usr/bin/xattr -cr "$STAGING_APP"

if [[ "$SIGN_IDENTITY" == "-" ]]; then
  /usr/bin/codesign --force --deep --sign - "$STAGING_APP"
  SIGNING_DESCRIPTION="ad-hoc 临时签名"
else
  /usr/bin/codesign --force --deep --options runtime --timestamp --sign "$SIGN_IDENTITY" "$STAGING_APP"
  SIGNING_DESCRIPTION="Developer ID：$SIGN_IDENTITY"
fi
/usr/bin/codesign --verify --deep --strict --verbose=2 "$STAGING_APP"

PROBE_JSON="$STAGING_ROOT/runtime-probe.json"
LOOPBACK_JSON="$STAGING_ROOT/loopback-probe.json"
PARSER_INPUT="$STAGING_ROOT/parser-input.json"
PARSER_OUTPUT="$STAGING_ROOT/parser-output.json"
/usr/bin/printf '{}\n' > "$PARSER_INPUT"
"$STAGING_EXECUTABLE" --runtime-probe "$PROBE_JSON"
"$STAGING_EXECUTABLE" --loopback-probe "$LOOPBACK_JSON"
"$STAGING_EXECUTABLE" --parser-assistant < "$PARSER_INPUT" > "$PARSER_OUTPUT"
"$PYTHON_BIN" -c '
import json, pathlib, sys
runtime = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
parser = json.loads(pathlib.Path(sys.argv[2]).read_text(encoding="utf-8"))
loopback = json.loads(pathlib.Path(sys.argv[3]).read_text(encoding="utf-8"))
names = {entry["name"]: entry for entry in runtime["checks"]}
assert runtime["frozen"] is True
assert names["内置 Python"]["ok"] is True
assert names["Pillow"]["ok"] is True
assert names["macOS WebView"]["ok"] is True
assert parser["results"] == []
assert loopback["ok"] is True and loopback["loopback"] is True and loopback["tokenized"] is True
' "$PROBE_JSON" "$PARSER_OUTPUT" "$LOOPBACK_JSON"

if ! find "$STAGING_APP/Contents" -iname 'Python*' -print -quit | /usr/bin/grep -q .; then
  echo "构建已停止：应用包中没有检测到内置 Python 运行时。" >&2
  exit 3
fi
if find "$STAGING_APP" -type d \( -name __pycache__ -o -name tests -o -name test -o -name '*.dSYM' -o -name 'backup*' \) -print -quit | /usr/bin/grep -q .; then
  echo "构建已停止：应用包仍包含缓存、测试或调试目录。" >&2
  exit 3
fi
if find "$STAGING_APP" -type f \( -name '*.log' -o -name '.DS_Store' -o -path '*/vendor/bin/bottle.py' \) -print -quit | /usr/bin/grep -q .; then
  echo "构建已停止：应用包仍包含日志或无用命令副本。" >&2
  exit 3
fi
if [[ ! -f "$STAGING_APP/Contents/Resources/LICENSE" || ! -f "$STAGING_APP/Contents/Resources/THIRD_PARTY_NOTICES.md" || ! -f "$STAGING_APP/Contents/Resources/THIRD_PARTY_LICENSES/README.txt" || ! -f "$STAGING_APP/Contents/Resources/assets/app.css" || ! -f "$STAGING_APP/Contents/Resources/assets/app-core.js" || ! -f "$STAGING_APP/Contents/Resources/assets/app.js" || ! -f "$STAGING_APP/Contents/Resources/assets/plugin.js" ]]; then
  echo "构建已停止：公开发行包缺少项目许可证或第三方许可声明或前端静态资源。" >&2
  exit 3
fi

NOTARY_STATUS="未公证"
if [[ -n "$NOTARY_PROFILE" ]]; then
  if [[ "$SIGN_IDENTITY" == "-" ]]; then
    echo "构建已停止：Apple 公证要求 Developer ID 签名，不能使用 ad-hoc 签名。" >&2
    exit 4
  fi
  NOTARY_ARCHIVE="$STAGING_ROOT/notary-upload.zip"
  /usr/bin/ditto -c -k --sequesterRsrc --keepParent "$STAGING_APP" "$NOTARY_ARCHIVE"
  /usr/bin/xcrun notarytool submit "$NOTARY_ARCHIVE" --keychain-profile "$NOTARY_PROFILE" --wait
  /usr/bin/xcrun stapler staple "$STAGING_APP"
  /usr/bin/xcrun stapler validate "$STAGING_APP"
  NOTARY_STATUS="已公证并装订票据"
fi

/usr/bin/ditto -c -k --sequesterRsrc --keepParent "$STAGING_APP" "$STAGING_ARCHIVE"
/usr/bin/shasum -a 256 "$STAGING_ARCHIVE" | /usr/bin/sed "s|  .*|  $ARCHIVE_NAME|" > "$STAGING_CHECKSUM"
ARCHIVE_LIST="$STAGING_ROOT/archive-list.txt"
LC_ALL=C /usr/bin/unzip -l "$STAGING_ARCHIVE" > "$ARCHIVE_LIST"
if ! LC_ALL=C /usr/bin/grep -F -q '/Contents/Resources/LICENSE' "$ARCHIVE_LIST"; then
  echo "发布已停止：ZIP 中没有检测到项目许可证。" >&2
  exit 3
fi
if ! LC_ALL=C /usr/bin/grep -F -q '/Contents/Resources/THIRD_PARTY_NOTICES.md' "$ARCHIVE_LIST"; then
  echo "发布已停止：ZIP 中没有检测到第三方许可声明。" >&2
  exit 3
fi
if ! LC_ALL=C /usr/bin/grep -F -q '/Contents/Resources/THIRD_PARTY_LICENSES/README.txt' "$ARCHIVE_LIST"; then
  echo "发布已停止：ZIP 中没有检测到第三方许可原文目录。" >&2
  exit 3
fi

mkdir -p "$DIST"
if [[ -e "$FINAL_APP" && ! -d "$FINAL_APP" ]]; then
  echo "发布已停止：目标应用路径存在且不是目录。" >&2
  exit 3
fi
rm -rf -- "$FINAL_APP"
mv "$STAGING_APP" "$FINAL_APP"
rm -f -- "$ARCHIVE" "$CHECKSUM"
mv "$STAGING_ARCHIVE" "$ARCHIVE"
mv "$STAGING_CHECKSUM" "$CHECKSUM"

INSTALLED_APP_STATUS="未安装"
if [[ "$INSTALL_TO_APPLICATIONS" == "1" && "${CI:-}" != "true" && -w "/Applications" ]]; then
  APP_INSTALL_STAGING="/Applications/.视频资源整理.app.staging.$$"
  rm -rf -- "$APP_INSTALL_STAGING"
  /usr/bin/ditto "$FINAL_APP" "$APP_INSTALL_STAGING"
  rm -rf -- "$APPLICATIONS_APP"
  mv "$APP_INSTALL_STAGING" "$APPLICATIONS_APP"
  /usr/bin/codesign --verify --deep --strict "$APPLICATIONS_APP"
  INSTALLED_APP_STATUS="$APPLICATIONS_APP"
fi

if [[ "$STAGING_ROOT" != "$ROOT/.build-staging.nosync" || -L "$STAGING_ROOT" ]]; then
  echo "发布已停止：构建暂存目录最终清理校验失败。" >&2
  exit 3
fi
rm -rf -- "$STAGING_ROOT"

echo "应用：$FINAL_APP"
echo "安装位置：$INSTALLED_APP_STATUS"
echo "压缩包：$ARCHIVE"
echo "校验值：$CHECKSUM"
echo "签名：$SIGNING_DESCRIPTION"
echo "公证：$NOTARY_STATUS"
