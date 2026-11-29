#!/usr/bin/env python3
"""Fetch the pinned Windows ffmpeg build used for first-frame previews.

The desktop bundle ships ``ffmpeg.exe`` so a machine without ffmpeg still gets
video covers.  The archive is pinned by URL and SHA-256: builds must be
reproducible and a tampered download must never end up inside a release.

Only ``bin/ffmpeg.exe`` and the upstream ``LICENSE`` are extracted; ``ffplay``
and ``ffprobe`` are not used by this application.
"""

from __future__ import annotations

import argparse
import hashlib
import shutil
import sys
import tempfile
from pathlib import Path
from urllib.request import Request, urlopen
import zipfile


FFMPEG_VERSION = "9.0.2"
FFMPEG_URL = f"https://www.gyan.dev/ffmpeg/builds/packages/ffmpeg-{FFMPEG_VERSION}-essentials_build.zip"
FFMPEG_SHA256 = "60f467265b1e312373dbcd92200c2618a74850f98d3d078e94296bb3fa2047ba"
FFMPEG_SOURCE = "https://www.gyan.dev/ffmpeg/builds/"

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT = ROOT / "vendor" / "ffmpeg"


def _download(url: str, destination: Path) -> str:
    digest = hashlib.sha256()
    request = Request(url, headers={"User-Agent": "short-video-picker-build"})
    with urlopen(request, timeout=120) as response, destination.open("wb") as handle:
        total = int(response.headers.get("Content-Length") or 0)
        read = 0
        while True:
            chunk = response.read(1024 * 1024)
            if not chunk:
                break
            handle.write(chunk)
            digest.update(chunk)
            read += len(chunk)
            if total:
                percent = read * 100 // total
                print(f"\r下载 ffmpeg {percent:3d}%（{read // (1024 * 1024)}/{total // (1024 * 1024)} MB）", end="")
    print()
    return digest.hexdigest()


def fetch(output: Path, force: bool = False) -> int:
    target = output / "bin" / "ffmpeg.exe"
    license_target = output / "LICENSE.txt"
    version_marker = output / "VERSION.txt"
    current_marker = version_marker.read_text(encoding="utf-8").strip() if version_marker.is_file() else ""
    expected_marker = f"{FFMPEG_VERSION}:{FFMPEG_SHA256}"
    if target.is_file() and license_target.is_file() and not force:
        if current_marker == expected_marker:
            print(f"ffmpeg {FFMPEG_VERSION} 已存在且版本匹配，跳过下载：{target}")
            return 0
        if not current_marker:
            import subprocess

            try:
                probe = subprocess.run(
                    [str(target), "-version"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                first_line = (probe.stdout or "").splitlines()[0] if probe.stdout else ""
                if f"ffmpeg version {FFMPEG_VERSION}" in first_line:
                    version_marker.write_text(expected_marker + "\n", encoding="utf-8")
                    print(f"ffmpeg {FFMPEG_VERSION} 本地缓存有效，已补记版本标记：{target}")
                    return 0
            except (OSError, subprocess.SubprocessError):
                pass

    with tempfile.TemporaryDirectory() as folder:
        archive = Path(folder) / "ffmpeg.zip"
        print(f"下载 {FFMPEG_URL}")
        digest = _download(FFMPEG_URL, archive)
        if digest != FFMPEG_SHA256:
            raise SystemExit(
                "下载校验失败：SHA-256 不匹配，已中止。\n"
                f"  期望 {FFMPEG_SHA256}\n  实际 {digest}"
            )
        with zipfile.ZipFile(archive) as bundle:
            members = {info.filename: info for info in bundle.infolist()}
            binary_name = next(
                (name for name in members if name.endswith("/bin/ffmpeg.exe")),
                "",
            )
            license_name = next((name for name in members if name.endswith("/LICENSE")), "")
            if not binary_name or not license_name:
                raise SystemExit("压缩包结构不符合预期：缺少 bin/ffmpeg.exe 或 LICENSE。")
            (output / "bin").mkdir(parents=True, exist_ok=True)
            with bundle.open(members[binary_name]) as source, target.open("wb") as destination:
                shutil.copyfileobj(source, destination, length=1024 * 1024)
            with bundle.open(members[license_name]) as source, license_target.open("wb") as destination:
                shutil.copyfileobj(source, destination)
            version_marker.write_text(expected_marker + "\n", encoding="utf-8")

    size = target.stat().st_size
    print(f"已放置 ffmpeg {FFMPEG_VERSION}：{target}（{size // (1024 * 1024)} MB）")
    print(f"上游许可：{FFMPEG_SOURCE}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--force", action="store_true", help="re-download even when present")
    args = parser.parse_args()
    if sys.platform != "win32":
        print("该脚本只用于 Windows 发行构建；macOS 构建不内置 ffmpeg。")
        return 0
    return fetch(args.output.resolve(), args.force)


if __name__ == "__main__":
    raise SystemExit(main())
