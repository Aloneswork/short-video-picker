# 视频资源整理 v2.12.1（Build 40）

发布日期：2026-11-29

本版本在 `v2.8.6` 基础上完成了 **Windows x64 完整适配与自包含发行**、**主程序模块化与安全加固**，并新增了可选的 **抖音收藏监控附属插件**。

## 支持平台

- **Windows 10 / 11（x64）**：提供开箱即用的自包含压缩包 `short-video-picker-v2.12.1-windows-x64.zip`（内置 Python 3.13 运行时、Pillow、pywebview 与 `ffmpeg.exe`，无需预装 Python 或 ffmpeg；界面基于系统 WebView2 Runtime，复杂作品页与插件扫描基于 Microsoft Edge）。
- **macOS 12+（Apple Silicon / arm64）**：由同一份源码维护（WebKit / PyObjC 后端与 `build_macos_app.sh` 均保持同步），可在 Mac 上直接从源码构建 `视频资源整理.app`。

## 本次主要更新（自 v2.8.6 以来）

### 1. 新增「抖音收藏监控」附属插件（默认关闭）
- **顶栏单一入口 & 随主程序启停**：通过顶栏「收藏监控」按钮打开（带运行态高亮与待处理角标）。插件默认关闭，开启后随主程序启动自动恢复监控，关闭开关或退出主程序时立即终止所有后台线程与无头浏览器子进程。
- **独立登录态 & 全程隐式静音禁播**：登录态仅保存在插件独立目录（不接触日常浏览器）；日常读取收藏夹、定时扫描与取消收藏均通过无头 Edge（`--headless=new` + `CREATE_NO_WINDOW`）后台隐式执行，绝不在前台打开抖音；结合 `--mute-audio`、CDP `Network.setBlockedURLs` 拦截音视频流与 `HTMLMediaElement.prototype.play` 覆写，彻底禁播静音；并完整适配 Microsoft Edge 151+ 及 Windows 兼容层自重启机制。
- **指定收藏夹 + 基点增量采集**：支持选择「全部收藏」或任意自建收藏夹，通过点选候选列表（选完自动收起，支持随时点击「收起列表」手动收回；当前基点仅显示视频名称且最多 2 排超出省略）或粘贴链接/ID 设定基点，内置滚动水位保护防止基点被删后误扫历史旧收藏；默认每 10 分钟自动增量采集并构造高速可解析链接，持久化保存至本地 `queue.sqlite3` 与 `pending_links.txt`。
- **可选后台预解析 & 解析后自动删链**：预解析功能默认关闭，关闭后完全隐藏相关操作按钮，保持极简直线流程；无论后台预解析还是主界面正式解析成功，都会自动删除对应的原分享链接。
- **解析成功后彻底取消收藏（可选自动 + 一键手动 + 防风控限速）**：支持勾选「解析成功后自动彻底取消收藏」（默认关闭），亦提供「一键彻底取消收藏」与单条取消/忽略按钮；内置基点视频保护锁，底层受 `UnfavoriteRateLimiter` 严格限速（每条 `1s + 随机 0~3s`，任意 3 秒滑动窗口内最多处理 3 条），遇到风控头、HTTP 403/429 或验证提示时立即自动熔断暂停。

### 2. Windows x64 完整适配与主程序增强
- **Windows 自包含构建**：新增 WebView2 / WinForms 桌面壳、原生 `user32` 剪贴板读写、`CREATE_NO_WINDOW` 消除子进程黑框闪烁、内置 `ffmpeg.exe` 视频首帧预览，以及完整的 PyInstaller 封包与自检脚本（`--runtime-probe`、`--loopback-probe`、`--parser-assistant`）。
- **主界面体验提升**：记住上次保存目录（`settings.json`）、保存栏新增「打开目录」与「取消保存」、本地解析记录支持单条删除/清空/一键填入输入框、流式解析增量渲染、前端拆分为 `index.html` + `assets/app.css` + `assets/app-core.js` + `assets/app.js` + `assets/plugin.js` 并启用 `Content-Security-Policy` 与 `no-referrer`。
- **安全与稳定性加固**：SSRF 防护（下载拒绝回环/链路本地地址）、CSV 导出防公式注入、过滤 Windows 保留设备文件名、修复 `HTTP 416` 断点续传与截断校验、解析子进程 `stderr` 并发排空与空闲超时看门狗（`PARSER-TIMEOUT`）、脱敏诊断包 UTF-8 与用户主目录脱敏修复。

## 本版验证

- Python 回归测试 **106 passed, 3 skipped**（覆盖核心解析、断点续传、安全防护、桌面桥接及收藏监控插件全流程与风控限速）。
- 前端检查：`node --check assets/app-core.js assets/app.js assets/plugin.js` 与 `node --test tests/test_hover_preview.mjs tests/test_selection_stream.mjs` 全部通过。
- Windows 自包含产物通过 `--runtime-probe`、`--loopback-probe` 与 `--parser-assistant` 真实往返自检（0 警告）。

## 发行与校验说明

- Windows 发行包：`short-video-picker-v2.12.1-windows-x64.zip`（57,014,183 字节）
- SHA-256：`ae691c3a3b4c2dfcb9e061e8bd553318ba2276fb882e8f4c0497c67ccbf315a7`
- 校验命令（PowerShell）：`Get-FileHash .\short-video-picker-v2.12.1-windows-x64.zip -Algorithm SHA256`（与附件 `SHA256SUMS.txt` 比对）。
- Windows 包未做代码签名，首次运行可能触发 SmartScreen 提示，核对来源与 SHA-256 后选择「更多信息 → 仍要运行」即可。
