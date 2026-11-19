# 视频资源整理 v2.9.0（Build 33）

发布日期：2026-11-19

## 本版新增

- 新增 Windows 10/11 x64 发行版：PyInstaller 目录式打包，内置 Python、Pillow、pywebview 与 .NET 桥，目标机器不需要安装 Python。
- 界面后端改为按平台选择：Windows 使用 Edge WebView2（WinForms），macOS 继续使用系统 WebKit。
- 新增 `platform_support.py` 统一平台差异：用户数据/日志/缓存目录、Edge 与 ffmpeg 发现、子进程创建与整树终止、剪贴板读取、WebView2 版本探测。
- 新增 `build_windows_app.ps1`：工具链与架构校验、测试、发行元数据校验、源码洁净度检查、第三方许可收集、PyInstaller 打包、打包产物自检、ZIP 与 SHA-256 生成。
- 新增 Windows CI 工作流，覆盖 Python 测试、语法检查、前端脚本检查与打包自检。

## 本版修复

- 解析子进程管道在 Windows 上强制 UTF-8，中文标题与提示不再因 ANSI 代码页损坏。
- 解析器的进程组终止改为平台实现：Windows 使用整树终止，残留的临时 Edge 配置目录会在下次启动时清理。
- 剪贴板读取不再依赖 `/usr/bin/pbpaste`，Windows 使用 user32 `CF_UNICODETEXT`，并处理剪贴板被占用的情况。
- 图片 JPEG 转换的兜底路径按平台选择：macOS 使用 `sips`，Windows 使用 .NET `System.Drawing`。
- 保存目录校验按平台拒绝裸盘根目录（`/` 与 `C:\`）。
- Edge 版本识别改为读取 Windows 文件版本资源，修正 Windows 上把 `Application` 目录名当成版本号的问题。
- 诊断信息中的 CLI 输出按平台解码，避免本地化输出触发 `UnicodeDecodeError`。

## 本版验证

- Python 回归测试 83 项通过（macOS 专有断言在 Windows 上跳过，Windows 专有断言在 macOS 上跳过）。
- 在 Windows 11 x64 上实测：WebView2 界面加载正常，无横向溢出；隔离的 Edge 无头会话可通过 CDP 打开页面并读取内容。
- 在 Windows 上实测公开抖音作品解析成功，并完成 8 MB 视频下载、SHA-256 二次保存去重。
- 打包产物通过 `--runtime-probe`、`--loopback-probe` 与 `--parser-assistant` 真实往返自检。

## 发行说明

- 自包含应用：Windows 压缩包内置 Python 运行时；macOS 仍为 `.app` 目录包。
- Windows 需要 Microsoft Edge WebView2 Runtime（Windows 11 自带），Edge 与 ffmpeg 为可选增强。
- Windows 包未做代码签名，首次运行可能触发 SmartScreen 提示；macOS 包继续使用 ad-hoc 临时签名，未公证。
- 校验方法：Windows 使用 `Get-FileHash 视频资源整理-v2.9.0-windows-x64.zip -Algorithm SHA256`，macOS 使用 `shasum -a 256`，与压缩包旁的 `SHA256SUMS.txt` 比对。
