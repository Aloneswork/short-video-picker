#!/usr/bin/env python3
"""Verify a freshly built Windows bundle before it is published.

Runs the same self-checks the macOS build script performs with shell tools:
the frozen runtime probe, the tokenized loopback preview probe, and a real
``--parser-assistant`` round trip through the packaged executable.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys


def _run_probe(executable: Path, flag: str, destination: Path, timeout: int = 180) -> dict:
    destination.unlink(missing_ok=True)
    completed = subprocess.run(
        [str(executable), flag, str(destination)],
        capture_output=True,
        timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if completed.returncode != 0 or not destination.is_file():
        raise SystemExit(
            f"{flag} 失败（退出码 {completed.returncode}）："
            f"{completed.stderr.decode('utf-8', 'replace')[-800:]}"
        )
    return json.loads(destination.read_text(encoding="utf-8"))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dist", required=True, help="COLLECT output directory")
    parser.add_argument("--work", required=True, help="staging directory for probe output")
    args = parser.parse_args()

    dist = Path(args.dist).resolve()
    work = Path(args.work).resolve()
    work.mkdir(parents=True, exist_ok=True)
    executable = dist / "视频资源整理.exe"
    if not executable.is_file():
        raise SystemExit(f"构建产物缺少可执行文件：{executable}")

    # PyInstaller 6 keeps data files and binaries in ``_internal`` by default.
    payload = dist / "_internal" if (dist / "_internal").is_dir() else dist

    runtime = _run_probe(executable, "--runtime-probe", work / "runtime-probe.json")
    loopback = _run_probe(executable, "--loopback-probe", work / "loopback-probe.json")

    parser_output = subprocess.run(
        [str(executable), "--parser-assistant"],
        input=b"{}\n",
        capture_output=True,
        timeout=180,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if parser_output.returncode != 0:
        raise SystemExit(f"打包后的解析助手退出异常：{parser_output.returncode}")
    parser_result = json.loads(parser_output.stdout.decode("utf-8"))

    checks = {entry["name"]: entry for entry in runtime["checks"]}
    assert runtime["frozen"] is True, "运行时摘要未标记为自包含构建"
    assert checks["内置 Python"]["ok"] is True, "内置 Python 不可用"
    assert checks["Pillow"]["ok"] is True, "Pillow 不可用"

    webview = checks["Windows WebView2"]
    if not webview["ok"]:
        # A headless build runner may simply not have the Evergreen runtime
        # installed.  The packaging itself is still validated through the frozen
        # WinForms/.NET imports, so only a broken binding is fatal here.
        if "未检测到" in str(webview["detail"]):
            print(f"提示：本机未安装 WebView2 Runtime（{webview['detail']}），跳过界面运行时检查。")
        else:
            raise SystemExit(f"WebView2 绑定损坏：{webview['detail']}")

    assert runtime["architecture"].lower() in {"amd64", "x86_64"}, runtime["architecture"]
    assert parser_result["results"] == [], parser_result
    assert loopback["ok"] and loopback["loopback"] and loopback["tokenized"], loopback

    required = [
        payload / "LICENSE",
        payload / "THIRD_PARTY_NOTICES.md",
        payload / "THIRD_PARTY_LICENSES" / "README.txt",
        payload / "index.html",
        payload / "version.json",
        payload / "assets" / "AppIcon.ico",
        payload / "assets" / "app.css",
        payload / "assets" / "app-core.js",
        payload / "assets" / "app.js",
        payload / "assets" / "plugin.js",
    ]
    missing = [str(path) for path in required if not path.is_file()]
    if missing:
        raise SystemExit("构建产物缺少许可证或界面资源：" + ", ".join(missing))

    forbidden: list[str] = []
    for path in dist.rglob("*"):
        name = path.name.lower()
        if path.is_dir() and name in {"__pycache__", "tests", "test"}:
            forbidden.append(str(path))
        elif path.is_file() and (name.endswith((".log", ".pyc")) or name == ".ds_store"):
            forbidden.append(str(path))
    if forbidden:
        raise SystemExit("构建产物仍包含缓存、测试或日志：" + ", ".join(forbidden[:5]))

    if not any(payload.glob("python3*.dll")):
        raise SystemExit("构建产物中没有检测到内置 Python 运行时。")

    ffmpeg_binary = payload / "bin" / "ffmpeg.exe"
    if ffmpeg_binary.is_file():
        # A release that ships the decoder must also see it at runtime; a
        # missing ffmpeg here is exactly the "no covers" regression.
        assert checks["ffmpeg"]["ok"] is True, f"内置 ffmpeg 未被识别：{checks['ffmpeg']['detail']}"

    warnings = runtime.get("warning_count", 0)
    print(f"构建校验通过：{executable}")
    print(f"运行时：Python {runtime['python']} · {runtime['architecture']} · 警告 {warnings} 项")
    for entry in runtime["checks"]:
        if not entry["ok"]:
            print(f"  · {entry['name']}：{entry['detail']}（{entry['level']}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
