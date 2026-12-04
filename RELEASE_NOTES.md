# 视频资源整理 v2.12.2（Build 47）

发布日期：2026-12-04

本版本在 `v2.8.6` 基础上完成了 **Windows x64 完整适配与自包含发行**、**macOS 全功能对齐与稳定性加固**、**主程序模块化与安全加固**，并新增了可选的 **抖音收藏监控附属插件**。

## 支持平台

- **Windows 10 / 11（x64）**：提供开箱即用的自包含压缩包 `short-video-picker-v2.12.2-windows-x64.zip`（内置 Python 3.13 运行时、Pillow、pywebview 与 `ffmpeg.exe`，无需预装 Python 或 ffmpeg；界面基于系统 WebView2 Runtime，复杂作品页与插件扫描基于 Microsoft Edge）。
- **macOS 12+（Apple Silicon / arm64）**：由同一份源码维护（WebKit / PyObjC 后端与 `build_macos_app.sh` 均保持同步），可在 Mac 上直接从源码构建 `视频资源整理.app`。

## 本次主要更新（自 v2.8.6 以来）

### 1. 新增「抖音收藏监控」附属插件（默认关闭）
- **顶栏单一入口 & 随主程序启停**：通过顶栏「收藏监控」按钮打开（带运行态高亮与待处理角标）。插件默认关闭，开启后随主程序启动自动恢复监控，关闭开关或退出主程序时立即终止所有后台线程与无头浏览器子进程。
- **独立登录态 & 全程隐式静音禁播**：登录态仅保存在插件独立目录（不接触日常浏览器）；日常读取收藏夹、定时扫描与取消收藏均通过无头 Edge（`--headless=new` + `CREATE_NO_WINDOW`）后台隐式执行，绝不在前台打开抖音；结合 `--mute-audio`、CDP `Network.setBlockedURLs` 拦截音视频流与 `HTMLMediaElement.prototype.play` 覆写，彻底禁播静音；并完整适配 Microsoft Edge 151+ 及 Windows 兼容层自重启机制。
- **指定收藏夹 + 基点增量采集**：支持选择「全部收藏」或任意自建收藏夹，通过点选候选列表（选完自动收起，支持随时点击「收起列表」手动收回；当前基点仅显示视频名称且最多 2 排超出省略）或粘贴链接/ID 设定基点，内置滚动水位保护防止基点被删后误扫历史旧收藏；默认每 10 分钟自动增量采集并构造高速可解析链接，持久化保存至本地 `queue.sqlite3` 与 `pending_links.txt`。
- **可选后台预解析 & 解析后自动删链**：预解析功能默认关闭，关闭后完全隐藏相关操作按钮，保持极简直线流程；无论后台预解析还是主界面正式解析成功，都会自动删除对应的原分享链接。
- **移交解析即清理 + 同步取消收藏（含基点保护与防风控限速）**：
  - 扫描从前往后一直读取直到命中基点视频或读完全部收藏，增量保存至本地 `queue.sqlite3` 与 `pending_links.txt`；单次最多移交 30 条进入主界面解析（剩余未移交的继续保留）。
  - 链接成功移交解析后，立即删除「4. 新发现的收藏」对应记录并同步在后台按风控节奏取消对应收藏；「5. 待取消」分区与「一键取消收藏」手动按钮始终可见，且扫描时会自动把基点上方仍未取消收藏（且未被手动忽略）的视频补入待取消列表。
  - **保留已设置的基点视频**：只要用户指定的基点视频仍在收藏夹中，每次扫描均保持基点不变（不再覆盖为最新视频）；仅当基点被用户自行从收藏夹删除时，才平滑回落至下方的滚动水位视频。
  - 底层优先调用抖音页面原生 `window.axiosInstance`（自动附带 `uifid`、`webid`、`bdms` 签名等认证与防伪头，异常时回退至 XHR）发送 `/aweme/v1/web/aweme/collect/`（`action=0`），受 `UnfavoriteRateLimiter` 严格限速（每条 `1s + 随机 0~3s`，任意 3 秒滑动窗口内最多处理 3 条），遇到风控头、HTTP 403/429 或验证提示时立即自动熔断暂停。
- **服务端登录态校验 & 掉线重登落盘加固 & slides 解析提速**：
  - 检测到抖音登录成功后不再秒关登录窗口：保留 30 秒并在登录窗口顶部与主程序同步提示开启页面中的「保存登录信息」以延长登录有效期，支持随时手动关窗或点击「立即完成并关闭 / 完成并关闭登录窗」，倒计时结束后自动优雅关窗落盘；
  - 修复 `DouyinSilentBrowser.close()` 在 CDP `Browser.close` 后未等待进程退出就发送进程组 `SIGTERM` 导致 `NetworkService` 来不及把新登录 Cookie 落盘到 `Default/Cookies`、进而后台验证误判未登录的问题；
  - 优先附着 `douyin.com` 页面标签、清理历史崩溃恢复状态防多标签干扰、避免登录中途误清刚写入的 Cookie，并补齐服务端登录二次确认与诊断日志；
  - 通过 `/aweme/v1/web/user/profile/self/` 校验真实登录态与用户昵称，修复过期 Cookie 误报与页面占位文案污染；
  - 将 `www.douyin.com/slides/<id>` 统一规范为官方可解析路由 `https://www.iesdouyin.com/share/slides/<id>/`，解决 `DY-PAGE-SHELL` 长时间超时失败问题。

### 2. Windows x64 / macOS 双端同步与主程序增强
- **Windows / macOS 双端自包含构建**：Windows 采用 WebView2 / WinForms 桌面壳与内置 `ffmpeg.exe`；macOS 采用 WKWebView / PyObjC 桌面壳（已适配 WKWebView CSP、独立进程组隔离、`--use-mock-keychain` Cookie 一致性及孤儿进程清理）。
- **缩略图高并发稳定性修复**：本地回环服务 `PreviewServer` 升级 `request_queue_size = 256` 与 `HTTP/1.1` 长连接，前端补齐 `thumb-blur` 懒加载与失败自动重试，视频封面拉取失败自动回退 `ffmpeg` 首帧截取。
- **主界面体验提升**：记住上次保存目录（`settings.json`）、保存栏新增「打开目录」与「取消保存」、本地解析记录支持单条删除/清空/一键填入输入框、流式解析增量渲染、前端拆分为 `index.html` + `assets/app.css` + `assets/app-core.js` + `assets/app.js` + `assets/plugin.js` 并启用 `Content-Security-Policy` 与 `no-referrer`。
- **安全与稳定性加固**：SSRF 防护（下载拒绝回环/链路本地地址）、CSV 导出防公式注入、过滤 Windows 保留设备文件名、修复 `HTTP 416` 断点续传与截断校验、解析子进程 `stderr` 并发排空与空闲超时看门狗（`PARSER-TIMEOUT`）、脱敏诊断包 UTF-8 与用户主目录脱敏修复。

## 本版验证

- Python 回归测试：macOS **119 passed, 7 skipped**、Windows **120 passed, 6 skipped**（覆盖核心解析、断点续传、安全防护、80 并发缩略图压测、视频首帧兜底、双端登录 Cookie 落盘与登录后 30 秒保留确认、桌面桥接及收藏监控插件全流程）。
- 前端检查：`node --check assets/app-core.js assets/app.js assets/plugin.js` 与 `node --test tests/test_hover_preview.mjs tests/test_selection_stream.mjs` 全部通过。
- macOS（Build 47）与 Windows x64（Build 47）自包含产物均通过 `--runtime-probe`、`--loopback-probe` 与 `--parser-assistant` 真实往返自检（0 警告）。

## 发行与校验说明

- Windows 发行包：`short-video-picker-v2.12.2-windows-x64.zip`（57,030,975 字节）
- SHA-256：`aaf871ce65c8534dc62c3b574facb7363bff0333dcaca7398af9c854bedc2523`
- 校验命令（PowerShell）：`Get-FileHash .\short-video-picker-v2.12.2-windows-x64.zip -Algorithm SHA256`（与附件 `SHA256SUMS.txt` 比对）。
- Windows 包未做代码签名，首次运行可能触发 SmartScreen 提示，核对来源与 SHA-256 后选择「更多信息 → 仍要运行」即可。
