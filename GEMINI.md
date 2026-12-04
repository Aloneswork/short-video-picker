# 项目记忆与进度对齐：视频资源整理（short-video-picker）

> 本文件作为仓库级长期记忆，持续对齐当前发行版本、架构约定与已落地功能进度。

## 当前版本与封包状态

- **当前版本**：`v2.12.2`（`Build 47`，见 `version.json`）
- **最新构建日期**：2026-12-04
- **macOS arm64 自包含封包（Build 47，最新）**：
  - 应用目录：`dist.nosync/视频资源整理.app`（ad-hoc 临时签名校验通过，`CFBundleVersion = 47`）
  - 发行压缩包：`dist.nosync/视频资源整理-v2.12.2-macOS-arm64.zip`
  - 自检结果：`--runtime-probe`、`--loopback-probe`、`--parser-assistant` 全部通过（0 错误、0 警告）。
- **Windows x64 自包含封包（Build 47，最新，已与 macOS 同步）**：
  - 应用目录：`dist.nosync/视频资源整理/视频资源整理.exe`
  - 发行压缩包：`dist.nosync/short-video-picker-v2.12.2-windows-x64.zip`（57,030,975 字节）
  - SHA-256：`aaf871ce65c8534dc62c3b574facb7363bff0333dcaca7398af9c854bedc2523`（见 `dist.nosync/SHA256SUMS.txt`）
  - 自检结果：`--runtime-probe`、`--loopback-probe`、`--parser-assistant` 全部通过（0 错误、0 警告）。
- **测试基线**：
  - Python `pytest`：macOS 119 passed, 7 skipped；Windows 120 passed, 6 skipped（含 `tests/test_favorites_plugin.py`、80 并发缩略图压测、视频首帧兜底、双端登录 Cookie 落盘与登录后 30 秒保留提示单测）
  - 前端检查：`node --check assets/app-core.js assets/app.js assets/plugin.js` 与 `node --test tests/test_hover_preview.mjs tests/test_selection_stream.mjs` 全部通过

## 版本演进记录

- **v2.9.0**：Windows x64 适配与自包含打包基础版（Edge WebView2 + 内置 ffmpeg + PyInstaller）。
- **v2.10.0（Build 35）**：前端模块化（`index.html` / `assets/app.css` / `assets/app-core.js` / `assets/app.js`）、CSP/no-referrer、记住保存目录、历史记录管理、原生剪贴板、安全加固与断点续传修复。
- **v2.11.0（Build 36）**：新增**抖音收藏监控附属插件**（`plugins/douyin_favorites.py` + `assets/plugin.js`）及主程序功能入口，完成全量回归测试与 Windows 封包。
- **v2.11.1（Build 37）**：修复 Edge 151+ 下携带 `--autoplay-policy=document-user-gesture-required` 导致浏览器启动前即崩溃退出（`0x80000003` / 登录窗未弹出）的问题。
- **v2.11.2（Build 38）**：修复 Windows 下从打包 GUI 启动 Edge 时兼容层自重启拉起新 PID 并令原启动桩返回状态码 `0` 导致程序误判“提前退出（状态 0）”与失去 CDP 监听/登录识别的问题；新增 `--edge-skip-compat-layer-relaunch`、退出码 `0` 的 CDP 端口宽限探测、CDP `Browser.close` 优雅关闭与残留同目录进程清理，以及 UI「检测登录状态」入口与空收藏夹列表快速返回优化。
- **v2.12.0（Build 39）**：预解析改为默认关闭并在关闭时完全隐藏相关操作按钮；简化优化全部插件按钮文案；新增「解析成功后彻底取消收藏」（可勾选自动 + 「一键彻底取消收藏」手动按钮），内置基点视频保护锁与防风控限速器 `UnfavoriteRateLimiter`（每条 `1s + 随机 0~3s`，任意 3 秒滑动窗口内最多 3 条，遇风控自动熔断暂停）。
- **v2.12.1（Build 40）**：移除输入区重复的收藏监控胶囊，仅保留顶栏「收藏监控」单一入口；指定基点视频后自动收起候选列表并支持通过「收起列表」手动收回；当前基点视频名称不再拼接 ID，并限制最多显示 2 排超出自动省略。
- **v2.12.2（Build 41 → 47，双端对齐与核心稳定性修复）**：
  - **macOS 完整适配与关键修复**：
    - `index.html` CSP `script-src` 补充 `'unsafe-eval'`，解决 macOS WKWebView 拦截 `pywebview 6.2.1` 动态 `new Function()` 桥接导致 `window.pywebview.api` 全空的问题；
    - `platform_support.py` / `public_browser.py` / `plugins/douyin_favorites.py` 补齐 POSIX 独立进程组（`start_new_session=True`）与 `pgid != os.getpgrp()` 兜底防护，防止关闭 Edge 时误杀主应用；
    - macOS 登录窗与后台无头扫描统一 `--use-mock-keychain`（保证 Cookie 加解密一致且无 Keychain 弹窗），补齐 macOS 孤儿插件 Edge 清理与关闭登录窗（0 页面）自动退出逻辑，支持 `~/Applications/Microsoft Edge.app`。
  - **登录校验、掉线重登 Cookie 落盘与全量基点扫描修复（双端通用）**：
    - 登录成功后不再秒关登录窗：增加 30 秒保留期（`LOGIN_POST_SUCCESS_HOLD_SECONDS = 30`），在抖音登录窗顶部注入悬浮倒计时横幅并在主程序同步提示开启页面中的「保存登录信息」以延长登录态，支持随时手动关窗或点击「立即完成并关闭 / 完成并关闭登录窗」提前落盘完成；
    - 修复 `DouyinSilentBrowser.close()` 在 CDP `Browser.close` 后立即发送进程组 `SIGTERM` 中断 `NetworkService` 刷盘导致新登录 Cookie 丢失（`Default/Cookies` 未更新、`RunningChromeVersion` 残留）的问题：先等待浏览器进程优雅退出（最长 12 秒）确保 Cookie 与 SQLite 日志完全落盘；
    - 升级 `connect_existing_page()` 优先附着 `douyin.com` 标签页，登录窗启动前清理历史 `exit_type: Crashed` 并传入 `--hide-crash-restore-bubble` 防止多标签崩溃恢复干扰，避免登录中途误清刚写入的 Cookie，并补齐服务端登录二次确认与结构化日志；
    - 新增 `verify_server_session()` 基于 `/aweme/v1/web/user/profile/self/` 做服务端真实登录态校验（修复仅凭过期 Cookie 误报 `已登录 · 未登录` 及 `/passport/web/account/info/` 返回 `1011` 误判的问题）；
    - 修复收藏夹滚动截断（滚动到底部 + `SCROLL_IDLE_ROUNDS = 6` + 动态顺延超时 + 增量扫描 `max_items=None`），从前往后一直读到命中基点或读完为止。
  - **slides 路由解析提速 40 倍（双端通用）**：
    - `build_parseable_douyin_url()` 与 `_canonical_douyin_url()` 将空壳路由 `www.douyin.com/slides/<id>` 统一转为抖音官方真实公开路由 `https://www.iesdouyin.com/share/slides/<id>/`，解决 `DY-PAGE-SHELL` 89 秒超时必败问题（实测降至 1.5~3.2 秒且 100% 成功）。
  - **移交解析与取消收藏闭环（双端通用）**：
    - 移除「获取链接后自动取消收藏」勾选框，保留「5. 待取消」手动一键取消；
    - 移交解析单次最多移交 30 条（剩余保留），启动解析后立即删除「4. 新发现的收藏」对应记录并同步后台限速取消收藏（支持连续分批追加队列）；
    - 扫描时自动检测基点上方尚未取消且未被手动「忽略」的视频补入「5. 待取消」，不再遗漏。
  - **缩略图并发加载与兜底修复（双端通用）**：
    - `PreviewServer` 升级 `request_queue_size = 256`、`daemon_threads = True` 与 `HTTP/1.1` 长连接（解决 `listen(5)` 导致 80 并发掉包 66 次破图问题）；
    - 前端 `thumb-blur` 补齐 `loading="lazy"`，本机 `127.0.0.1` 缩略图加载失败自动退避重试 2 次；
    - 视频封面图拉取失败时自动兜底回退 `ffmpeg` 首帧截取，拦截非图片字节误缓存。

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
   - 通过 CDP 捕获抖音网页版收藏接口直接构造规范可解析链接（`https://www.douyin.com/video|note/<aweme_id>` 与 `https://www.iesdouyin.com/share/slides/<aweme_id>/`），不打开单个视频页。
4. **基点增量识别、移交即删链与风控彻底取消收藏**：
   - 支持指定收藏夹与基点视频（带 `watermark_ids` 滚动水位防删基点回扫）；增量扫描从前往后一直读到命中基点或读完全部收藏为止。
   - 增量保存至 `queue.sqlite3` 与 `pending_links.txt`；单次最多移交 30 条解析（剩余保留），移交启动解析后立即删除「4. 新发现的收藏」对应记录并同步在后台按风控限速取消对应收藏。
   - 「5. 待取消」支持手动一键/单条取消收藏与「忽略」；扫描时会自动把基点上方仍未取消收藏且未被忽略的视频补入「5. 待取消」（跳过 `baseline_aweme_id` 保护基点）；底层优先通过 `window.axiosInstance`（异常回退 XHR）调用 `/aweme/v1/web/aweme/collect/`（`action=0`），受 `UnfavoriteRateLimiter` 严格限速（每条 `1s + 随机 0~3s`，3 秒滑动窗口内最多 3 条）并在风控头/403/429/验证提示时立即熔断暂停。

## 常用开发与封包命令

- 运行测试：`.\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider`（macOS：`./.venv/bin/python -m pytest -q -p no:cacheprovider`）
- 前端检查：`node --check assets/app-core.js assets/app.js assets/plugin.js`
- 同步版本元数据：`.\.venv\Scripts\python.exe scripts/sync_release_metadata.py --check`
- Windows 一键封包：`.\build_windows_app.cmd`（版本单一来源为 `version.json`）
- macOS 一键封包：`./build_macos_app.sh`（每次封包递增 `version.json` 中的 `build` 号）
