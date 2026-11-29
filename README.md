<div align="center">
  <img src="assets/app-icon-macos.png" width="96" alt="视频资源整理图标">
  <h1>视频资源整理</h1>
  <p>面向公开抖音分享链接的本地批量解析、筛选与下载工具。现已支持 Windows x64 与 macOS（Apple Silicon）。</p>
  <p>
    <a href="https://github.com/Aloneswork/short-video-picker/releases/latest"><img alt="Latest release" src="https://img.shields.io/github/v/release/Aloneswork/short-video-picker?display_name=tag&sort=semver"></a>
    <a href="https://github.com/Aloneswork/short-video-picker/actions/workflows/ci-windows.yml"><img alt="Windows CI" src="https://img.shields.io/github/actions/workflow/status/Aloneswork/short-video-picker/ci-windows.yml?label=Windows%20CI"></a>
    <a href="https://github.com/Aloneswork/short-video-picker/actions/workflows/ci.yml"><img alt="macOS CI" src="https://img.shields.io/github/actions/workflow/status/Aloneswork/short-video-picker/ci.yml?label=macOS%20CI"></a>
    <a href="LICENSE"><img alt="MIT License" src="https://img.shields.io/badge/license-MIT-blue.svg"></a>
    <img alt="Windows 10/11 x64" src="https://img.shields.io/badge/Windows-10%2F11%20x64-0078D4?logo=windows">
    <img alt="macOS 12+" src="https://img.shields.io/badge/macOS-12%2B%20arm64-black?logo=apple">
  </p>
</div>

当前发行版：**v2.12.1（Build 40）**。应用默认在本机处理输入、历史、缩略图和下载任务，不需要登录抖音，也不会导入浏览器 Cookie。只有用户主动开启“第三方主页”模式时，公开主页链接才会发送给 XiaoT API；只有用户主动开启内置的“抖音收藏监控插件”并扫码登录后，插件才会在独立目录保存插件登录态并后台隐式监控指定收藏夹。

![主界面：粘贴公开抖音分享内容并解析](assets/screenshots/main-window.png)

## 支持平台

| 平台 | 运行要求 | 发行形态 |
| --- | --- | --- |
| **Windows 10/11（x64）** | 系统自带 WebView2 Runtime + Microsoft Edge | GitHub Releases 提供开箱即用自包含压缩包（内置 Python 3.13 与 `ffmpeg.exe`） |
| **macOS 12+（Apple Silicon / arm64）** | 系统 WebKit + Microsoft Edge（可选安装 `ffmpeg`） | 同一份源码，使用 `build_macos_app.sh` 本地构建 `视频资源整理.app` |

## 功能亮点

- 单批最多处理 30 个输入链接，支持普通视频、图集、Live 图、`/slides/` 和匿名网页可见的“限时日常”。
- 普通视频返回多个公开码率时可选择清晰度，默认使用可识别的最高码率。
- 下载使用稳定 `.part` 文件断点续传（含 `HTTP 416` 自愈与截断校验）；支持记住保存目录、一键打开目录、随时取消保存与失败项重试。
- 同名文件用 SHA-256 判断内容重复；同名但内容不同的文件会安全改名。
- 缩略图使用限时、随机令牌的本机缓存地址，避免数 MB base64 数据在子进程与 WebView 间传输。
- 最近 1000 条解析记录保存在本机，支持搜索、筛选、单条填入/删除、一键清空并导出 CSV（含防公式注入转义）或 TXT。
- 运行诊断可检查内置 Python、Pillow、WebView2 / WebKit、Edge 和 ffmpeg，并导出 UTF-8 脱敏诊断包。
- **抖音收藏监控附属插件（默认关闭）**：位于顶栏「收藏监控」入口，开启后随主程序自动启停；使用独立插件配置目录，后台无头静音禁播（拦截音视频流 + 覆写播放方法），每隔 10 分钟按用户指定的收藏夹与基点视频增量采集新增收藏链接；支持按需开启后台预解析（默认关闭，关闭时隐藏相关按钮）、解析成功后自动删除原分享链接，以及可选自动或一键彻底取消收藏（含基点保护与 `1s + 随机 0~3s`、任意 3 秒内最多 3 条的风控限速）。
- 解析失败保留明确错误码，可对单条内容原位重新解析。

> 完整版本变更记录见 [RELEASE_NOTES.md](RELEASE_NOTES.md)。

## 下载与安装

从 [GitHub Releases](https://github.com/Aloneswork/short-video-picker/releases/latest) 下载：

```text
short-video-picker-v2.12.1-windows-x64.zip      # Windows 10/11 x64
```

macOS 产物由同一份源码构建（见“构建自包含应用”），本仓库的自动发布流程只产出 Windows 包；需要 macOS 包时在 Mac 上运行 `build_macos_app.sh`。

### Windows x64

解压后双击目录内的 `视频资源整理.exe`。压缩包已经内置 Python 运行时、Pillow 与 pywebview，目标机器不需要安装 Python。

运行前请确认系统具备以下组件（Windows 11 默认自带）：

- **Microsoft Edge WebView2 Runtime**：界面渲染必需。缺失时程序会直接报错，可从微软官网安装 Evergreen Runtime。
- **Microsoft Edge**：解析公开作品页时的渲染器。绝大多数作品页必须由真实浏览器渲染才能拿到媒体地址，纯 HTTP 只能覆盖少数场景。
- **ffmpeg**：已内置在压缩包的 `_internal\bin\ffmpeg.exe`（约 100 MB，压缩包因此约 60 MB），用于没有公开封面时的视频首帧预览。不需要另外安装。

当前 Windows 包没有代码签名证书，首次运行可能触发 SmartScreen 提示。请核对文件来源后选择“更多信息 → 仍要运行”，不要关闭系统级安全保护。下载后可以校验 SHA-256：

```powershell
Get-FileHash .\short-video-picker-v2.12.1-windows-x64.zip -Algorithm SHA256
```

期望值见同一 Release 的 `SHA256SUMS.txt`。

### macOS（Apple Silicon）

macOS 产物仍由同一份源码构建，构建脚本和平台绑定都没有移除：解压后将 `视频资源整理.app` 拖入“应用程序”文件夹，再双击运行。当前公开包使用 ad-hoc 临时签名，未经过 Apple Developer ID 公证；首次打开若被拦截，请在 Finder 中按住 Control 点击应用，选择“打开”。

## 使用说明

1. 在抖音复制公开作品的分享内容。
2. 打开应用，将一条或多条分享内容粘贴到输入框；可以每行一条，也可以直接粘贴整段分享文案。
3. 点击“解析链接”，等待各条结果出现。
4. 按需筛选视频或图片、选择视频清晰度，并勾选要保存的资源。
5. 选择保存位置，点击“保存已选资源”。如有失败项，可在底部直接重试。
6. 顶栏左侧时钟按钮可查看、搜索和导出本地解析记录；诊断按钮可检查当前运行环境。

若要测试一个公开主页，可开启输入区的“第三方主页”开关后粘贴主页分享文案。程序会自动提取其中的抖音链接，多轮请求 XiaoT API 并合并视频和图片结果。该接口不返回主页作品总数或图集所属作品，因此结果可能不完整；关闭开关时仍使用原有的本地作品解析流程。

应用不会绕过私密、好友、付费、登录可见或已删除内容。页面结构变化、区域差异或频率限制都可能导致公开解析失效；请在 Issue 中附上错误码和经过脱敏的最小复现信息。

## 运行依赖与降级行为

- **平台 WebView**：macOS 使用系统 WebKit（PyObjC）；Windows 使用 Edge WebView2（pythonnet + WinForms）。界面和缩略图缓存服务都只绑定随机端口的 `127.0.0.1`，不向局域网或公网开放。
- **Microsoft Edge**：解析器会启动一个独立、无头、临时用户目录的 Edge，通过 CDP 读取已渲染的公开页面。刻意不回退到 Google Chrome，避免接管用户日常浏览器配置。
- **ffmpeg**：Windows 包已内置（`_internal\bin\ffmpeg.exe`），运行时优先使用它；缺失不会阻止媒体解析和保存，但无公开封面的视频预览会为空。macOS 包不内置，使用系统 `PATH` 或 Homebrew 中的 ffmpeg。
- **Pillow**：已经随应用打包，不依赖系统图像工具。

## 数据与隐私

| 数据 | Windows 位置 | macOS 位置 |
| --- | --- | --- |
| 轮转日志 | `%LOCALAPPDATA%\视频资源整理\logs\app.log` | `~/Library/Logs/视频资源整理/app.log` |
| 解析历史 | `%LOCALAPPDATA%\视频资源整理\parse_history.sqlite3` | `~/Library/Application Support/视频资源整理/parse_history.sqlite3` |
| 缩略图缓存 | `%LOCALAPPDATA%\视频资源整理\cache\previews` | `~/Library/Caches/视频资源整理/previews` |
| 收藏监控插件数据（仅开启时） | `%LOCALAPPDATA%\视频资源整理\plugins\douyin_favorites\` | `~/Library/Application Support/视频资源整理/plugins/douyin_favorites/` |

日志上限为 1 MB，保留 5 个备份；URL 查询参数和无关路径会脱敏。诊断包只包含运行环境摘要和脱敏日志，不包含 Cookie、浏览器配置或媒体文件。解析器使用系统临时目录下的独立 Edge 配置目录，解析结束即删除；被强制终止时残留的目录会在下次启动时清理。

“第三方主页”默认关闭。开启后，程序会把一个公开抖音主页链接发送给 `api.s0o1.com`，第三方会看到当前网络 IP；程序不会向其发送 Cookie。第三方服务的可用性、数据保留和返回完整性不受本项目控制，请勿输入私密主页或敏感信息。

## 反馈、建议与贡献

- 遇到可复现的问题：[提交 Bug](https://github.com/Aloneswork/short-video-picker/issues/new?template=bug_report.yml)
- 希望增加或改进功能：[提出建议](https://github.com/Aloneswork/short-video-picker/issues/new?template=feature_request.yml)
- 一般问题、经验分享和未成形的想法：[参与 Discussions](https://github.com/Aloneswork/short-video-picker/discussions)
- 准备贡献代码：阅读 [CONTRIBUTING.md](CONTRIBUTING.md)
- 发现安全漏洞：按 [SECURITY.md](SECURITY.md) 私下报告，不要创建公开 Issue

请勿在公开 Issue 中提交 Cookie、令牌、个人路径、真实用户媒体或无权公开的链接。

## 从源码运行

两个平台都要求 Python 3.13（64 位）；构建和 CI 的 JavaScript 语法检查还需要 Node.js 22。

Windows：

```powershell
git clone https://github.com/Aloneswork/short-video-picker.git
cd short-video-picker
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev-windows.txt
.\.venv\Scripts\python.exe desktop.py
```

macOS：

```sh
python3.13 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
python desktop.py
```

测试（两个平台相同）：

```sh
python -m pytest -q -p no:cacheprovider
```

## 构建自包含应用

Windows（输出 `dist.nosync\视频资源整理\` 与 `short-video-picker-v2.12.1-windows-x64.zip`）：

```powershell
.\build_windows_app.cmd
```

（若已放开 PowerShell 脚本执行策略，也可直接运行 `.\build_windows_app.ps1`。）

macOS（输出 `dist.nosync/视频资源整理.app` 与对应 ZIP）：

```sh
PYTHON_BIN="$PWD/.venv/bin/python" ./build_macos_app.sh
```

Windows 构建脚本会依次执行：工具链与架构校验 → 测试 → 发行元数据校验 → 源码洁净度检查 → 第三方许可收集 → ffmpeg 获取与校验 → PyInstaller 打包 → 打包产物自检（`--runtime-probe`、`--loopback-probe`、`--parser-assistant` 真实往返）→ 生成 ZIP 与 SHA-256。`vendor/` 只是本机可选依赖镜像，不会上传 GitHub；只有显式传入 `-UseLocalVendor`（macOS 为 `USE_LOCAL_VENDOR=1`）才会读取。版本号、Build 和公共上限以 `version.json` 为单一来源。

ffmpeg 由 `scripts/fetch_windows_ffmpeg.py` 下载并校验 SHA-256，缓存在 `vendor/ffmpeg/`（不入库）。不想内置 GPL 版 ffmpeg 时用 `build_windows_app.cmd -SkipFfmpeg`，此时需用户自行安装 ffmpeg 才能生成封面。

完整开发约定见 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 项目范围与免责声明

本工具只读取公开网页已经返回的资源，不登录、不导入 Cookie，也不绕过访问控制。请只保存你拥有、已获授权，或平台规则和当地法律允许保存的内容。项目与抖音及其关联公司无隶属、授权或背书关系。

本项目专注抖音公开分享链接，目前提供 Windows x64 与 macOS arm64 两个发行形态；两者的差异集中在 `platform_support.py`（用户目录、Edge 与 ffmpeg 发现、子进程与剪贴板）。现有实现保留自有 CDP 客户端与抖音专用解析结构，没有引入 Playwright，也没有抽象多平台适配器。

## 上游与致谢

本项目源自 [Aloneswork/short-video-picker](https://github.com/Aloneswork/short-video-picker)（v2.8.6），Windows x64 适配在其基础上完成：平台路径、Edge 与 ffmpeg 发现、WebView2 后端、子进程与剪贴板、Windows 打包与自检流程。解析器、界面与下载逻辑沿用上游设计。上游项目同样以 MIT License 发布。

## 许可证

项目源码采用 [MIT License](LICENSE) 开源。第三方组件继续适用各自许可证，详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
