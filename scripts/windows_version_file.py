#!/usr/bin/env python3
"""Render the Windows executable version resource from version.json.

Windows Explorer shows the product name, version and copyright from an embedded
resource instead of the macOS ``Info.plist``. Generating it keeps version.json
the single source of truth for both distributions.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
CONFIG = json.loads((ROOT / "version.json").read_text(encoding="utf-8"))
VERSION = str(CONFIG["version"])
BUILD = str(int(CONFIG["build"]))
APP_NAME = "视频资源整理"

TEMPLATE = """# UTF-8
VSVersionInfo(
  ffi=FixedFileInfo(
    filevers={numbers},
    prodvers={numbers},
    mask=0x3f,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
  ),
  kids=[
    StringFileInfo(
      [
        StringTable(
          '080404B0',
          [
            StringStruct('CompanyName', '视频资源整理'),
            StringStruct('FileDescription', '{name}'),
            StringStruct('FileVersion', '{version}.{build}'),
            StringStruct('InternalName', '{name}'),
            StringStruct('LegalCopyright', 'MIT License'),
            StringStruct('OriginalFilename', '{name}.exe'),
            StringStruct('ProductName', '{name}'),
            StringStruct('ProductVersion', '{version}.{build}'),
          ]
        )
      ]
    ),
    VarFileInfo([VarStruct('Translation', [2052, 1200])])
  ]
)
"""


def version_numbers() -> str:
    parts = []
    for chunk in VERSION.split("."):
        digits = "".join(character for character in chunk if character.isdigit())
        parts.append(int(digits or 0))
    while len(parts) < 3:
        parts.append(0)
    parts.append(int(BUILD))
    return "(" + ", ".join(str(part) for part in parts[:4]) + ")"


def render() -> str:
    return TEMPLATE.format(numbers=version_numbers(), name=APP_NAME, version=VERSION, build=BUILD)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    target = Path(args.output)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render(), encoding="utf-8")
    print(f"Windows 版本资源已生成：{target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
