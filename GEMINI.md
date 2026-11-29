# 项目记忆与进度对齐：视频资源整理（short-video-picker）

> 本文件作为仓库级长期记忆，持续对齐当前发行版本、架构约定与已落地功能进度。

## 当前版本与封包状态

- **当前版本**：`v2.12.1`（`Build 40`，见 `version.json`）
- **最新构建日期**：2026-11-29
- **Windows x64 自包含封包**：
  - 应用目录：`dist.nosync/视频资源整理/视频资源整理.exe`
  - 发行压缩包：`dist.nosync/short-video-picker-v2.12.1-windows-x64.zip`（57,014,183 字节）
  - SHA-256：`ae691c3a3b4c2dfcb9e061e8bd553318ba2276fb882e8f4c0497c67ccbf315a7`（见 `dist.nosync/SHA256SUMS.txt`）
  - 自检结果：`--runtime-probe`、`--loopback-probe`、`--parser-assistant` 全部通过，运行时警告 0 项。
- **测试基线**：
  - Python `pytest`：106 passed, 3 skipped（含 `tests/test_favorites_plugin.py`）
  - 前端检查：`node --check assets/app-core.js assets/app.js assets/plugin.js` 与 `node --test tests/test_hover_preview.mjs tests/test_selection_stream.mjs` 全部通过

## 版本演进记录

- **v2.9.0**：Windows x64 适配与自包含打包基础版（Edge WebView2 + 内置 ffmpeg + PyInstaller）。
- **v2.10.0（Build 35）**：前端模块化（`index.html` / `assets/app.css` / `assets/app-core.js` / `assets/app.js`）、CSP/no-referrer、记住保存目录、历史记录管理、原生剪贴板、安全加固与断点续传修复。
- **v2.11.0（Build 36）**：新增**抖音收藏监控附属插件**（`plugins/douyin_favorites.py` + `assets/plugin.js`）及主程序功能入口，完成全量回归测试与 Windows 封包。
- **v2.11.1（Build 37）**：修复 Edge 151+ 下携带 `--autoplay-policy=document-user-gesture-required` 导致浏览器启动前即崩溃退出（`0x80000003` / 登录窗未弹出）的问题。
- **v2.11.2（Build 38）**：修复 Windows 下从打包 GUI 启动 Edge 时兼容层自重启拉起新 PID 并令原启动桩返回状态码 `0` 导致程序误判“提前退出（状态 0）”与失去 CDP 监听/登录识别的问题；新增 `--edge-skip-compat-layer-relaunch`、退出码 `0` 的 CDP 端口宽限探测、CDP `Browser.close` 优雅关闭与残留同目录进程清理，以及 UI「检测登录状态」入口与空收藏夹列表快速返回优化。
- **v2.12.0（Build 39）**：预解析改为默认关闭并在关闭时完全隐藏相关操作按钮；简化优化全部插件按钮文案；新增「解析成功后彻底取消收藏」（可勾选自动 + 「一键彻底取消收藏」手动按钮），内置基点视频保护锁与防风控限速器 `UnfavoriteRateLimiter`（每条 `1s + 随机 0~3s`，任意 3 秒滑动窗口内最多 3 条，遇风控自动熔断暂停）。
- **v2.12.1（Build 40）**：移除输入区重复的收藏监控胶囊，仅保留顶栏「收藏监控」单一入口；指定基点视频后自动收起候选列表并支持通过「收起列表」手动收回；当前基点视频名称不再拼接 ID，并限制最多显示 2 排超出自动省略。

## 抖音收藏监控附属插件核心约定（不可破坏）

1. **默认关闭 & 随主程序启停**：
   - `state.json` 中 `enabled`、`auto_preparse`、`auto_unfavorite` 全部默认 `false`。未开启时不启动任何后台线程或浏览器。
   - 在主程序开启后，监控线程随主程序启动自动恢复（`PickerApi.start_plugins()`）；关闭开关或退出主程序（`PickerApi.shutdown()`）时立即终止后台线程、无头 Edge 及预解析/取消收藏任务。
2. **主程序单一入口与极简 UI**：
   - 仅保留顶栏右侧带文案按钮 `#plugin-button`（`收藏监控` + 状态高亮 + 待处理角标），不在输入区重复放置入口按钮。
   - 关闭预解析（`auto_preparse == false`）时，彻底隐藏批量与单条预解析按钮及多余文案。
   - 当前基点视频仅显示名称（不拼接数字 ID）且最多显示 2 排（`-webkit-line-clamp: 2` 省略），选完基点自动收起候选列表并可随时点「收起列表」收回。
3. **隐式静音禁播运行 & Edge 151+ Windows 兼容性约束**：
   - 独立持久化配置目录：`%LOCALAPPDATA%\视频资源整理\plugins\douyin_favorites\browser_profile`，不碰用户日常浏览器。
   - **禁止向 Edge 传递 `--autoplay-policy=...`**：实测 Microsoft Edge 151+ 传入该参数会在创建窗口前直接触发 `0x80000003` 崩溃退出。
   - **Windows 登录窗口必须处理 Edge 兼容层自重启**：显式传递 `--edge-skip-compat-layer-relaunch`；若启动进程返回 `0` 须在宽限期内探测 CDP 调试端口，不可立刻报错；`is_running()` 以 CDP 存活兜底，`close()` 优先调用 CDP `Browser.close` 让 Cookie 落盘并优雅关闭跨 PID 实例，启动前清理残留同目录 Edge 进程。
   - 日常收藏夹读取、每 10 分钟定时扫描与彻底取消收藏必须使用无头 Edge（`--headless=new` + `CREATE_NO_WINDOW`），不得在前台打开抖音。
   - 强制 `--mute-audio` + `--disable-restore-session-state` + CDP `Network.setBlockedURLs` 拦截音视频流 + `SILENT_NO_AUTOPLAY_SCRIPT` 覆写 `HTMLMediaElement.prototype.play`（登录窗口亦同步注入静音禁播脚本）。
   - 通过 CDP 捕获抖音网页版收藏接口直接构造规范可解析链接（`https://www.douyin.com/video|note|slides/<aweme_id>`），不打开单个视频页。
4. **基点增量识别、解析后删链与风控彻底取消收藏**：
   - 支持指定收藏夹与基点视频（带 `watermark_ids` 滚动水位防删基点回扫）。
   - 增量保存至 `queue.sqlite3` 与 `pending_links.txt`；无论后台预解析成功还是主界面解析成功，均自动删除对应的原分享链接。
   - 正式解析成功后自动记入 `unfavorite_queue`（自动跳过 `baseline_aweme_id` 保护基点）：开启 `auto_unfavorite` 时自动触发，关闭时可随时通过「一键彻底取消收藏」手动触发；底层在登录态无头页面通过 XHR 调用 `/aweme/v1/web/aweme/collect/`（`action=0`），受 `UnfavoriteRateLimiter` 严格限速（每条 `1s + 随机 0~3s`，3 秒滑动窗口内最多 3 条）并在风控头/403/429/验证提示时立即熔断暂停。

## 常用开发与封包命令

- 运行测试：`.\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider`
- 前端检查：`node --check assets/app-core.js assets/app.js assets/plugin.js`
- 同步版本元数据：`.\.venv\Scripts\python.exe scripts/sync_release_metadata.py --check`
- Windows 一键封包：`.\build_windows_app.cmd`（版本单一来源为 `version.json`）
