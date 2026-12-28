<div align="center">
  <img src="assets/app-icon-macos.png" width="96" alt="视频资源整理图标">
  <h1>视频资源整理</h1>
  <p>面向抖音公开分享链接的本地批量解析、筛选、下载与收藏监控桌面工具，支持 Windows x64 与 macOS（Apple Silicon）。</p>
  <p>
    <a href="https://github.com/Aloneswork/short-video-picker/releases/latest"><img alt="Latest release" src="https://img.shields.io/github/v/release/Aloneswork/short-video-picker?display_name=tag&sort=semver"></a>
    <a href="https://github.com/Aloneswork/short-video-picker/actions/workflows/ci-windows.yml"><img alt="Windows CI" src="https://img.shields.io/github/actions/workflow/status/Aloneswork/short-video-picker/ci-windows.yml?label=Windows%20CI"></a>
    <a href="https://github.com/Aloneswork/short-video-picker/actions/workflows/ci.yml"><img alt="macOS CI" src="https://img.shields.io/github/actions/workflow/status/Aloneswork/short-video-picker/ci.yml?label=macOS%20CI"></a>
    <a href="LICENSE"><img alt="MIT License" src="https://img.shields.io/badge/license-MIT-blue.svg"></a>
    <img alt="Windows 10/11 x64" src="https://img.shields.io/badge/Windows-10%2F11%20x64-0078D4?logo=windows">
    <img alt="macOS 12+" src="https://img.shields.io/badge/macOS-12%2B%20arm64-black?logo=apple">
  </p>
</div>

> 当前发行版：**v3.0.1（Build 54）** · 完整版本更新说明见 [RELEASE_NOTES.md](RELEASE_NOTES.md)

![主界面：粘贴公开抖音分享内容并解析](assets/screenshots/main-window.png)

## 简介

**视频资源整理**是一款本地优先的桌面工具：默认在你的本机完成链接解析、缩略图预览、文件筛选、历史记录和断点续传下载，**无需登录抖音，也不会读取日常浏览器 Cookie**。

针对高频整理收藏的场景，应用同时内置了**默认关闭**的「抖音收藏监控」附属插件，可按用户指定的收藏夹与基点视频在后台隐式增量抓取新收藏链接，并在解析成功后按防风控节奏自动取消对应收藏；主程序还支持关闭窗口收起到后台常驻（macOS 右上角菜单栏 / Windows 系统托盘）。

---

## 核心功能

### 1. 批量解析、筛选与稳定下载
- **多形态公开作品支持**：单批最多处理 **30** 条分享链接，支持普通视频、图集、Live 图（`/slides/` 与 `/note/` 优先经由系统内置 WebView 解析完整内嵌详情，自动归入视频组且保留全部动态视频）及匿名网页可见的“限时日常”。
- **流式展示与清晰度选择**：解析结果增量流式渲染，支持按视频/图片筛选、隐藏已保存项、多码率清晰度切换（默认选最高可识别码率）以及单条失败原位重试。
- **高并发缩略图预览**：内置本机回环预览服务（`HTTP/1.1` 长连接 + `request_queue_size = 256` + 随机令牌），前端支持懒加载与失败退避重试；无公开封面或封面拉取失败时自动调用 `ffmpeg` 截取首帧兜底。
- **可靠保存与去重**：使用 `.part` 临时文件支持断点续传（含 `HTTP 416` 自愈与截断校验）；基于 SHA-256 判断同名文件是否真正重复，避免误覆写；自动记住上次保存目录，提供一键打开目录、取消保存与失败项批量重试。

### 2. 抖音收藏监控插件（可选 · 默认关闭）
- **单一入口 & 随主程序启停**：入口位于顶栏右侧「收藏监控」按钮（带运行态高亮与待处理角标）。未开启时不启动任何后台线程或内置 WebView；开启后随主程序自动恢复监控，关闭开关或退出主程序时立即清理全部会话。
- **系统内置 WebView & 全程静音禁播**：插件完全基于系统内置 WebView（macOS 原生 `WKWebView` / Windows 原生 `WebView2`）与独立持久化存储，**无需安装或拉起外部 Microsoft Edge**，既不碰用户日常浏览器，也避免了 macOS 跨 App 权限拦截提示。日常扫描与取消收藏均在隐藏 WebView 中静默执行，并叠加原生静音/媒体拦截与覆写 `HTMLMediaElement.prototype.play`，绝不在前台弹窗或出声。
- **登录态加固与服务端校验**：点击「登录抖音」直接弹出应用自带的原生 WebView 登录窗（自动拦截 `bitbrowser://` 等自定义协议探测），与后台静默监控实时共享同一隔离持久化存储，消灭关窗 Cookie 落盘竞态；检测到登录成功后保留 30 秒倒计时提示，方便用户在页面开启「保存登录信息」以延长有效期（支持随时提前关闭），并通过服务端接口校验真实登录状态与昵称。
- **基点增量扫描与熔断保护**：支持选择「全部收藏」或任意自建收藏夹，点选或粘贴链接设定基点视频（始终保留用户设定基点，并内置滚动水位与未命中熔断保护，防止基点失效后误扫历史收藏）；扫描从最新一条一直读取至命中基点或列表末尾，增量保存至本机 `queue.sqlite3` 与 `pending_links.txt`。
- **解析后清理 + 防风控取消收藏**：单次最多移交 30 条链接进入主界面解析（剩余保留），**解析成功后**自动清理「4. 新发现的收藏」对应记录并同步在后台限速取消对应收藏（失败项保留重试）；退出账号时自动清空全部扫描记录、待取消队列与基点；同时保留「5. 待取消」手动一键/单条取消与「忽略」入口。取消收藏优先调用页面原生 `window.axiosInstance`（失败回退 XHR），内置基点保护锁与 `UnfavoriteRateLimiter` 严格限速（每条 `1s + 随机 0~3s`，任意 3 秒滑动窗口内最多 3 条，遇风控立即熔断暂停）。
- **可选后台预解析**：默认关闭（关闭时完全隐藏相关按钮），按需开启后可在后台提前解析新收藏并自动清除原分享链接。

### 3. 原生后台运行、本地记录、运行诊断与安全边界
- **原生后台运行与托盘常驻**：点击窗口 `×` 收起到后台静默运行（macOS 隐藏 Dock 并在屏幕右上角菜单栏常驻图标，Windows 隐藏居中任务栏图标并在右下角系统托盘常驻图标）；点击 `-` 保持系统原生前台最小化；左键状态栏/托盘图标直接唤出主窗口，右键菜单支持「显示主窗口 / 查看监控状态 / 退出程序」（存在解析结果或活跃任务时二次确认）。
- **本地解析记录**：自动保留最近 **1000** 条解析记录，支持关键词搜索、按成功/失败筛选、一键回填输入框、单条删除、按当前筛选删除/导出或二次确认清空，以及导出 CSV（带防公式注入转义）或 TXT。
- **运行诊断**：内置一键环境检查（Python、Pillow、WebView2 / WebKit、内置页面解析引擎、ffmpeg），支持导出 UTF-8 脱敏诊断包。
- **纵深安全设计**：前端启用 `Content-Security-Policy` 与 `no-referrer`；下载端拦截回环/链路本地地址（SSRF 防护）并过滤 Windows 保留设备名；解析子进程具备并发排空与超时看门狗。

---

## 支持平台与下载

| 平台 | 运行要求 | 获取方式 |
| --- | --- | --- |
| **Windows 10 / 11（x64）** | 系统内置 WebView2 Runtime（无需外部桌面浏览器） | [GitHub Releases](https://github.com/Aloneswork/short-video-picker/releases/latest) 直接下载 `short-video-picker-v3.0.1-windows-x64.zip`（内置 Python 3.13、Pillow、pywebview 与 `ffmpeg.exe`） |
| **macOS 12+（Apple Silicon / arm64）** | 系统内置 WebKit / `WKWebView`（无需外部浏览器，可选安装 `ffmpeg`） | 与 Windows 共用同一份源码，使用 `./build_macos_app.sh` 本地构建 `视频资源整理.app` 与 `视频资源整理-v3.0.1-macOS-arm64.zip`（默认自动安装至 `/Applications/视频资源整理.app`） |

### Windows x64 安装说明
1. 从 [GitHub Releases](https://github.com/Aloneswork/short-video-picker/releases/latest) 下载 `short-video-picker-v3.0.1-windows-x64.zip` 与 `SHA256SUMS.txt`。
2. （推荐）在 PowerShell 中核对校验值：
   ```powershell
   Get-FileHash .\short-video-picker-v3.0.1-windows-x64.zip -Algorithm SHA256
   ```
3. 解压后双击目录内的 `视频资源整理.exe` 即可运行，无需预先安装 Python 或 ffmpeg。
4. Windows 发行包未做商业代码签名，首次启动如遇 SmartScreen 提示，核对来源与校验值后选择「更多信息 → 仍要运行」即可。

### macOS（Apple Silicon）构建与运行说明
1. 在 Mac 上完成源码依赖安装后执行 `./build_macos_app.sh`，产物输出至 `dist.nosync/视频资源整理.app`，并在本地环境自动安装更新到 `/Applications/视频资源整理.app`（可通过 `INSTALL_TO_APPLICATIONS=0` 跳过）。
2. 从「应用程序」打开运行；产物采用 ad-hoc 临时签名，首次打开若被拦截，可在 Finder 中按住 Control 点击应用并选择「打开」。

---

## 使用说明

### 常规批量解析与下载
1. 在抖音复制一条或多条公开作品的分享文案或链接。
2. 粘贴至主界面输入框（支持每行一条或直接粘贴整段分享文本），点击「解析链接」。
3. 在结果区按需筛选视频/图片、切换视频清晰度并勾选目标资源。
4. 确认保存目录后点击「保存已选资源」；如有个别失败项可在底部一键重试。

### 使用「抖音收藏监控」插件（可选）
1. 点击顶栏「收藏监控」打开插件面板并开启总开关。
2. 点击「登录抖音」在独立静音登录窗完成登录；登录成功后窗口会保留 30 秒倒计时提示，建议勾选页面中的「保存登录信息」再完成关闭。
3. 刷新并选择要监控的收藏夹，点选或粘贴链接设定「基点视频」。
4. 插件将按设定间隔在后台静默扫描基点上方的新增收藏；点击「解析全部」即可分批（单次最多 30 条）移交主界面解析并同步在后台限速取消收藏，也可随时在「5. 待取消」手动管理。

### 第三方主页模式（可选 · 默认关闭）
开启输入区的「第三方主页」复选框后，可粘贴单个公开主页链接，通过 `api.s0o1.com`（XiaoT API）拉取公开作品列表。开启该模式会将目标主页链接发送至第三方接口并暴露当前网络 IP（程序不发送 Cookie），且第三方接口不返回作品总数，结果可能不完整；关闭后即回到纯本地作品解析模式。

---

## 数据位置与隐私说明

| 数据类型 | Windows 路径 | macOS 路径 |
| --- | --- | --- |
| 轮转日志（上限 1 MB × 5 份） | `%LOCALAPPDATA%\视频资源整理\logs\app.log` | `~/Library/Logs/视频资源整理/app.log` |
| 本地解析记录 | `%LOCALAPPDATA%\视频资源整理\parse_history.sqlite3` | `~/Library/Application Support/视频资源整理/parse_history.sqlite3` |
| 偏好设置（如保存目录） | `%LOCALAPPDATA%\视频资源整理\settings.json` | `~/Library/Application Support/视频资源整理/settings.json` |
| 缩略图缓存 | `%LOCALAPPDATA%\视频资源整理\cache\previews` | `~/Library/Caches/视频资源整理/previews` |
| 收藏监控插件数据（仅开启时） | `%LOCALAPPDATA%\视频资源整理\plugins\douyin_favorites\` | `~/Library/Application Support/视频资源整理/plugins/douyin_favorites/` |

- 常规公开解析使用无痕内存会话（macOS `WKWebsiteDataStore.nonPersistentDataStore`）或临时无痕目录（Windows WebView2 `IsInPrivateModeEnabled`），单次解析结束后即刻销毁。
- 导出的诊断包仅包含运行环境摘要和脱敏日志，不含 Cookie、浏览器配置或媒体文件。
- 所有本地服务（界面与缩略图缓存）均仅监听随机端口的 `127.0.0.1`，不对外暴露。

---

## 项目结构

```text
.
├── app.py / desktop.py               # 应用入口、pywebview 桌面壳与前后端桥接 API
├── core.py                           # 链接提取、页面解析、下载器、断点续传与历史记录
├── webview_browser.py                # 跨平台系统内置 WebView 会话引擎（macOS WKWebView / Windows WebView2）
├── public_browser.py                 # 公开作品/Live 图解析与内置无痕 WebView 封装
├── parser_assistant.py               # 独立流式解析子进程
├── tray_support.py                   # 跨平台后台常驻与系统状态栏/托盘支持
├── platform_support.py               # Windows / macOS 平台路径、ffmpeg 发现与进程隔离
├── preview_cache.py                  # 本机回环缩略图缓存服务与 ffmpeg 首帧兜底
├── plugins/douyin_favorites.py       # 抖音收藏监控附属插件（静默扫描、队列存储与风控取消收藏）
├── index.html & assets/              # 模块化前端界面（app.css / app-core.js / app.js / plugin.js）
├── scripts/                          # 元数据同步、源码洁净度检查、ffmpeg 拉取与打包校验脚本
├── tests/                            # Python（pytest）与前端（node:test）自动化测试套件
├── build_windows_app.cmd / .ps1      # Windows x64 自包含构建入口
├── build_macos_app.sh                # macOS arm64 自包含构建与自动安装入口
└── version.json                      # 版本号、Build 号与公共上限单一配置源
```

---

## 开发与自包含构建

双平台均要求 **Python 3.13（64 位）**，前端检查与 CI 需要 **Node.js 22**。

### 从源码运行
**Windows（PowerShell）**：
```powershell
git clone https://github.com/Aloneswork/short-video-picker.git
cd short-video-picker
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev-windows.txt
.\.venv\Scripts\python.exe desktop.py
```

**macOS（zsh / bash）**：
```sh
git clone https://github.com/Aloneswork/short-video-picker.git
cd short-video-picker
python3.13 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
python desktop.py
```

### 运行测试与检查
```sh
python -m pytest -q -p no:cacheprovider
for f in assets/app-core.js assets/app.js assets/plugin.js; do node --check "$f"; done
node --test tests/test_hover_preview.mjs tests/test_selection_stream.mjs
python scripts/sync_release_metadata.py --check
```

### 构建自包含发行包
- **Windows x64**（输出 `dist.nosync\视频资源整理\`、`short-video-picker-v3.0.1-windows-x64.zip` 与 `SHA256SUMS.txt`）：
  ```powershell
  .\build_windows_app.cmd
  ```
  > 如不希望内置 GPL 版 `ffmpeg.exe`，可使用 `.\build_windows_app.ps1 -SkipFfmpeg`。
- **macOS arm64**（输出 `dist.nosync/视频资源整理.app` 与 `视频资源整理-v3.0.1-macOS-arm64.zip`）：
  ```sh
  PYTHON_BIN="$PWD/.venv/bin/python" ./build_macos_app.sh
  ```

构建流程会自动执行测试、发行元数据校验、源码洁净度检查、第三方许可收集、PyInstaller 打包以及真实产物自检（`--runtime-probe`、`--loopback-probe`、`--parser-assistant`）。更多开发规范见 [CONTRIBUTING.md](CONTRIBUTING.md)。

---

## 反馈、免责声明与许可证

- **问题反馈与交流**：[提交 Bug](https://github.com/Aloneswork/short-video-picker/issues/new?template=bug_report.yml) · [功能建议](https://github.com/Aloneswork/short-video-picker/issues/new?template=feature_request.yml) · [参与讨论](https://github.com/Aloneswork/short-video-picker/discussions) · [安全漏洞报告](SECURITY.md) · [支持项目](SPONSORSHIP.md)
- **使用边界与免责声明**：本工具不绕过私密、好友、付费、权限限制或已删除内容。请仅保存你拥有、已获授权，或平台规则及当地法律允许保存的内容。本项目与抖音及其关联公司无任何隶属、授权或背书关系。
- **开源许可**：项目源码采用 [MIT License](LICENSE) 开源；内置及依赖的第三方组件适用各自许可证，详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
