# 视频资源整理 v3.1.1（Build 56）

发布日期：2026-12-28

本版本聚焦**桌面媒体工作台体验与「去 AI 味」视觉重塑**：重构收藏监控浮窗信息架构（去框套框、队列优先双视图、可视化扫描间隔）、清理主界面与素材卡片视觉噪音、升级分段筛选与自适应折叠输入栏（空态/清空时垂直置中显示），并补齐空格键 QuickLook 预览与全局快捷键工作流。

## 支持平台

- **Windows 10 / 11（x64）**：提供开箱即用的自包含压缩包 `short-video-picker-v3.1.1-windows-x64.zip`（内置 Python 3.13 运行时、Pillow、pywebview 与 `ffmpeg.exe`，无需预装 Python、ffmpeg 或打开外部桌面 Edge；界面、复杂作品页解析与收藏监控全部基于系统 WebView2 Runtime 隔离运行）。
- **macOS 12+（Apple Silicon / arm64）**：由同一份源码维护（全链路基于系统内置 WebKit / `WKWebView` 与 PyObjC），零外部浏览器依赖，不跨包访问 `/Applications/` 下的其他 App。

## v3.1.0 桌面媒体工作台与视觉升级

### 1. 「去 AI 味」信息减噪与素材画布呼吸感
- **顶栏极简化**：移除常驻产品副标题与独立诊断图标，收敛为低调版本号入口（`v3.1.0`），点击即可查看本机运行诊断；仅在出现提醒或异常时点亮状态提醒点。
- **卡片角标减噪（标签只给例外）**：在已分类的「视频 / Live 图」与「图片」区块内隐藏重复的普通类型药丸，仅保留 **`Live 图`** 与保存/重复/失败等例外状态标；序号与左下角预览按钮改为悬停/聚焦时轻显，平时让缩略图干净呼吸。
- **去掉装饰性 Emoji 与多余阴影/大圆角**：图片占位图由系统彩色 Emoji `🖼` 替换为单色极简 SVG，移除登录横幅装饰性 `✅`；统一收敛全站过度 `999px` 药丸圆角与重阴影，强化组内紧凑、组间呼吸的间距节奏。

### 2. 收藏监控浮窗重构（去框套框 · 队列优先）
- **双视图分段切换（待处理 / 监控设置）**：移除 5 层嵌套边框卡片与大段解释性文案，改用留白与极细分割线层次；账号与收藏夹就绪后打开默认直达「待处理」视图（新发现 + 待取消收藏），右上角状态栏直接提供「立即扫描」。
- **可视化操作控件**：将常用扫描间隔升级为可视化分段胶囊（`5分 / 10分 / 30分 / 60分`）并同步支持自定义分钟数；历史记录筛选与主工具栏均统一升级为原生风格分段控制器（`全部 | 视频 | 图片`）。

### 3. 态随势变工作台与桌面快捷键流
- **空态与工作态自适应**：打开或清空后的空态时输入区在窗口内垂直水平双置中聚焦，并在收藏监控有新发现时展示一键直达快捷条；开始解析或载入预解析结果后，输入区自动收拢为紧凑单行命令条（含实时进度与一键展开/清空），将 90% 窗口面积让给素材墙。
- **零摩擦导入与键盘流**：新增可选「粘贴即解析」开关（本地持久化）与画布全局智能粘贴；支持 **`Space` 空格键 QuickLook 预览**（悬停/聚焦卡片即看即播、预览中空格暂停/关闭）、**`⌘/Ctrl+↵`** 解析、**`⌘/Ctrl+S`** 保存、**`⌘/Ctrl+A`** 全选可见、**`⌘/Ctrl+L`** 展开聚焦输入区。

## v3.0.0 核心架构升级

### 0. 全链路切换为系统内置 WebView（macOS WKWebView / Windows WebView2）
- **v3.1.1（Build 56）体验细节修复**：
  - 为 macOS `WKWebView` 与 Windows `WebView2` 增加自定义协议拦截（`WKNavigationDelegate` / `NavigationStarting`），静默拦截抖音登录页的 `bitbrowser://` 等反检测自定义协议探测，彻底消除 macOS Finder「未设定用来打开 URL ... 的应用程序」弹窗；
  - 在 macOS `Info.plist` 启用 `LSUIElement=true`（主窗口启动后自动升为常规前台应用，后台解析子进程保持静默），消除首次打开或解析时 Dock 栏出现两个图标（其中之一跳动）的问题；
  - 精简双端状态栏/托盘右键菜单，移除冗余的「收起到后台」项（仅保留「显示主窗口 / 状态 / 退出程序」），并修复 macOS 右键菜单弹出锚点偏移导致首项被 `^` 箭头折叠遮挡的问题；macOS 构建脚本默认自动安装更新至 `/Applications/视频资源整理.app`。
- **新增统一内置 WebView 会话引擎**（`webview_browser.py`）：
  - **公开作品/Live 图解析（`PublicBrowser`）**：macOS 采用 `WKWebsiteDataStore.nonPersistentDataStore()` 无痕内存会话、Windows 采用 `WebView2` `IsInPrivateModeEnabled` 临时会话，独立后台静默运行，零外部浏览器依赖、零磁盘残留。
  - **抖音收藏监控（`DouyinSilentBrowser`）**：macOS 采用按插件目录隔离的持久化 `WKWebsiteDataStore`（macOS 14+ 使用固定 UUID 独立数据仓库，不接触 Safari 或主界面存储），Windows 采用插件目录下独立 `WebView2` `UserDataFolder`。点击「登录抖音」直接弹出本应用自带的原生登录窗口，登录态与后台静默监控实时共享同一隔离数据仓库，从根上消灭 Edge 关窗 Cookie 落盘竞态与 macOS「已阻止 App 更改其他 App」拦截弹窗；退出登录时同步彻底清空 WebView 持久化存储。
  - **静默禁播与无侵入 API 捕获**：通过原生静音/禁播策略与 `document_start` 脚本拦截音视频播放并被动采集收藏接口 JSON，不改动页面原有请求头与防伪签名。
  - **运行时诊断升级**：诊断中心移除对本机 Microsoft Edge 的强制检查，改为检测系统内置 WebView 解析引擎。

## 既往功能汇总（v2.8.6 ～ v2.12.3）

### 1. 新增「抖音收藏监控」附属插件（默认关闭）
- **顶栏单一入口 & 随主程序启停**：通过顶栏「收藏监控」按钮打开（带运行态高亮与待处理角标）。插件默认关闭，开启后随主程序启动自动恢复监控，关闭开关或退出主程序时立即终止所有后台线程与无头浏览器子进程。
- **独立登录态 & 全程隐式静音禁播**：登录态仅保存在插件独立目录（不接触日常浏览器）；日常读取收藏夹、定时扫描与取消收藏均通过无头 Edge（`--headless=new` + `CREATE_NO_WINDOW`）后台隐式执行，绝不在前台打开抖音；结合 `--mute-audio`、CDP `Network.setBlockedURLs` 拦截音视频流与 `HTMLMediaElement.prototype.play` 覆写，彻底禁播静音；并完整适配 Microsoft Edge 151+ 及 Windows 兼容层自重启机制。
- **指定收藏夹 + 基点增量采集**：支持选择「全部收藏」或任意自建收藏夹，通过点选候选列表（选完自动收起，支持随时点击「收起列表」手动收回；当前基点仅显示视频名称且最多 2 排超出省略）或粘贴链接/ID 设定基点，内置滚动水位保护防止基点被删后误扫历史旧收藏；默认每 10 分钟自动增量采集并构造高速可解析链接，持久化保存至本地 `queue.sqlite3` 与 `pending_links.txt`。
- **可选后台预解析 & 解析后自动删链**：预解析功能默认关闭，关闭后完全隐藏相关操作按钮，保持极简直线流程；无论后台预解析还是主界面正式解析成功，都会自动删除对应的原分享链接。
- **解析成功后清理 + 同步取消收藏（含基点熔断保护、退登清理与防风控限速）**：
  - 扫描从前往后一直读取直到命中基点视频或读完全部收藏；若基点与所有备用记录均未命中，则自动熔断暂停本轮入队与取消收藏，防止误伤历史收藏；
  - 单次最多移交 30 条进入主界面解析（剩余保留），**仅在解析成功后**自动清理「4. 新发现的收藏」对应记录并在后台限速取消对应收藏（失败项保留原链接方便重试）；退出账号时自动清空全部扫描记录、待取消队列、基点及缓存；
  - **保留已设置的基点视频**：只要用户指定的基点视频仍在收藏夹中，每次扫描均保持基点不变（不再覆盖为最新视频）；仅当基点被用户自行从收藏夹删除时，才平滑回落至下方的滚动水位视频。
  - 底层优先调用抖音页面原生 `window.axiosInstance`（自动附带 `uifid`、`webid`、`bdms` 签名等认证与防伪头，异常时回退至 XHR）发送 `/aweme/v1/web/aweme/collect/`（`action=0`），受 `UnfavoriteRateLimiter` 严格限速（每条 `1s + 随机 0~3s`，任意 3 秒滑动窗口内最多处理 3 条），遇到风控头、HTTP 403/429 或验证提示时立即自动熔断暂停。
- **服务端登录态校验 & 掉线重登落盘加固 & slides 解析提速**：
  - 检测到抖音登录成功后不再秒关登录窗口：保留 30 秒并在登录窗口顶部与主程序同步提示开启页面中的「保存登录信息」以延长登录有效期，支持随时手动关窗或点击「立即完成并关闭 / 完成并关闭登录窗」，倒计时结束后自动优雅关窗落盘；
  - 修复 `DouyinSilentBrowser.close()` 在 CDP `Browser.close` 后未等待进程退出就发送进程组 `SIGTERM` 导致 `NetworkService` 来不及把新登录 Cookie 落盘到 `Default/Cookies`、进而后台验证误判未登录的问题；
  - 优先附着 `douyin.com` 页面标签、清理历史崩溃恢复状态防多标签干扰、避免登录中途误清刚写入的 Cookie，并补齐服务端登录二次确认与诊断日志；
  - 通过 `/aweme/v1/web/user/profile/self/` 校验真实登录态与用户昵称，修复过期 Cookie 误报与页面占位文案污染；
  - 将 `www.douyin.com/slides/<id>` 统一规范为官方可解析路由 `https://www.iesdouyin.com/share/slides/<id>/`，解决 `DY-PAGE-SHELL` 长时间超时失败问题。

### 2. Windows x64 / macOS 双端同步与主程序增强
- **修复 Live 图（`/slides/` 与 `/note/`）动态视频被降级为静态图 + 修复 macOS 收起后台后状态栏图标消失（v2.12.3 Build 52）**：
  - 抖音移动分享页（`iesdouyin.com/share/note/<id>/`）的 SSR 数据会剥离 Live 图每条图片的动态视频流仅返回静态封面图；新版对 `/slides/` 与 `/note/` 链接优先使用本地 Edge 解析完整内嵌详情（移动分享页仅在 Edge 失败时兜底），同时要求图文页在脚本加载完成后再结束轮询并对带 `Live 图动态视频` 标记的条目跳过视觉指纹去重，确保多条 Live 图完整保留全部动态视频。
  - 修复 macOS 收起后台时调用 `NSApp.hide_(None)` 使进程滞留 `isHidden=True` 导致 `NSStatusItem` 状态栏图标在 `Accessory` 模式下消失的问题，改为 `deactivate()` + `Accessory` 并在切换后二次校验可见性；状态栏图标预缩放为 36×36（@2x Retina，18pt）并设置固定 `autosaveName`（兼容 Thaw 等菜单栏管理工具记住固定显示位置），右键改用原生 `popUpMenuPositioningItem` 弹出菜单。
- **原生后台运行与右上角/系统托盘常驻（双端通用，Build 51 强化）**：点击窗口关闭按钮（macOS 左上角 `×` / Windows 右上角 `×`）自动收起到后台静默运行且不在前台挂起（macOS 切为 Accessory 模式隐藏 Dock 并在屏幕右上角菜单栏常驻图标，Windows 隐藏居中任务栏图标并在右下角系统托盘常驻图标），直到在状态栏/托盘图标上右键选择「退出程序」（未保存结果或活跃任务弹窗确认）；点击最小化按钮（`-`）保持系统默认前台最小化到 Dock / 任务栏；双端均支持左键状态栏/托盘图标直接唤出主窗口、右键弹出菜单（显示主窗口 / 收起到后台 / 监控状态 / 退出程序）。Build 51 修复 Windows WinForms `MethodInvoker` 跨线程调用与 `FormClosing` 异步隐藏（避免 `ShowInTaskbar` 触发句柄重建导致托盘不可用或 WebView2 异常），并统一 macOS 状态栏图标左键唤窗/右键菜单交互与屏幕变化事件防抖。
- **全链路可靠性与筛选体验升级（Build 49）**：
  - 修复长文件名截断丢序号导致的并发下载同名覆盖、断点续传 `Content-Range` 与错误网页响应校验、连续解析旧卡片 DOM 索引碰撞、解析中载入预解析锁死界面、同封面不同 Live 流被视觉指纹误去重，以及 CI/构建脚本 `node --check` 多参数漏检问题；
  - 筛选栏明确区分「保存全部已选」与「仅存可见」、历史记录新增清空二次确认 / 按当前筛选删除与导出 /「部分成功」状态；多条单视频采用紧凑多列网格、主页模式防跨作者混入并补充封面/标题与增量重试；提升浅深色文字对比度、大图视频单击暂停与左右方向键切换、托盘精确复用监控状态并检查活跃任务退出确认。
- **Windows / macOS 双端自包含构建**：Windows 采用 WebView2 / WinForms 桌面壳与内置 `ffmpeg.exe`；macOS 采用 WKWebView / PyObjC 桌面壳（已适配 WKWebView CSP、独立进程组隔离、`--use-mock-keychain` Cookie 一致性及孤儿进程清理）。
- **缩略图高并发稳定性修复**：本地回环服务 `PreviewServer` 升级 `request_queue_size = 256` 与 `HTTP/1.1` 长连接，前端补齐 `thumb-blur` 懒加载与失败自动重试，视频封面拉取失败自动回退 `ffmpeg` 首帧截取。
- **主界面体验提升**：记住上次保存目录（`settings.json`）、保存栏新增「打开目录」与「取消保存」、本地解析记录支持单条删除/清空/一键填入输入框、流式解析增量渲染、前端拆分为 `index.html` + `assets/app.css` + `assets/app-core.js` + `assets/app.js` + `assets/plugin.js` 并启用 `Content-Security-Policy` 与 `no-referrer`。
- **安全与稳定性加固**：SSRF 防护（下载拒绝回环/链路本地地址）、CSV 导出防公式注入、过滤 Windows 保留设备文件名、修复 `HTTP 416` 断点续传与截断校验、解析子进程 `stderr` 并发排空与空闲超时看门狗（`PARSER-TIMEOUT`）、脱敏诊断包 UTF-8 与用户主目录脱敏修复。

## 本版验证

- Python 回归测试 **144 passed, 7 skipped**（macOS，覆盖核心解析、内置 WebView 会话与自定义协议拦截、并发安全命名、断点续传范围与载荷校验、安全防护、80 并发缩略图压测、视频首帧兜底、Live 去重保护、主页作者一致性、双端登录 Cookie 落盘与 30 秒保留确认、基点熔断、退登全清、解析后取消收藏、原生后台与托盘常驻、筛选历史及收藏监控插件全流程）。
- 前端检查：逐文件 `node --check`（`app-core.js` / `app.js` / `plugin.js`）与 `node --test tests/test_hover_preview.mjs tests/test_selection_stream.mjs` 全部通过。
- macOS（v3.1.1 Build 56）自包含产物已通过 `--runtime-probe`、`--loopback-probe` 与 `--parser-assistant` 真实往返自检（0 警告），并已安装至 `/Applications/视频资源整理.app`；Windows x64 源码与 CI 已同步。

## 发行与校验说明

- Windows 发行包：`short-video-picker-v3.1.1-windows-x64.zip`（Windows 发行构建将随 GitHub Actions 自动生成）
- 校验命令（PowerShell）：`Get-FileHash .\short-video-picker-v3.1.1-windows-x64.zip -Algorithm SHA256`（与附件 `SHA256SUMS.txt` 比对）。
- Windows 包未做代码签名，首次运行可能触发 SmartScreen 提示，核对来源与 SHA-256 后选择「更多信息 → 仍要运行」即可。
